"""Shared types, validation primitives, and bounded transport helpers for supplier adapters.

Adapter modules are named strictly by wire format, never by vendor brand,
domain, or endpoint path; real endpoints and credentials live only in `.env`.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from urllib.parse import quote, quote_plus, unquote, unquote_plus

MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_FEED_BYTES = 20 * 1024 * 1024
MAX_PAGES = 25
MAX_ITEMS_PER_SUPPLIER = 10_000
TOTAL_FETCH_DEADLINE_SECONDS = 45.0
PER_REQUEST_TIMEOUT_SECONDS = 25.0
BALANCE_FETCH_TIMEOUT_SECONDS = 8.0
MAX_PRICE_USD = Decimal("1000000")
MAX_PRICE_AMOUNT = Decimal("10000000000")
MAX_SOLD_OR_STOCK = 100_000_000

_CURRENCY_RE = re.compile(r"^[A-Z0-9]{2,12}$")
_CURSOR_KEYS = ("nextCursor", "next_cursor", "nextUrl", "next_url", "nextPageUrl", "next_page_url")
_NEXT_PAGE_KEYS = ("nextPage", "next_page")
_CURRENT_PAGE_KEYS = ("page", "currentPage", "current_page")
_HAS_MORE_KEYS = ("hasMore", "has_more")
_TOTAL_PAGES_KEYS = ("totalPages", "total_pages", "last_page", "lastPage", "pages")
_TOTAL_COUNT_KEYS = ("total", "totalCount", "total_count", "count")
MAX_SECRET_DECODE_PASSES = 5
MAX_SECRET_DECODE_VARIANTS = 24
USD_EQUIVALENT_CURRENCIES = frozenset({"USD", "USDT"})


@dataclass(frozen=True)
class SupplierConnection:
    profile_key: str
    adapter: str
    products_url: str
    balance_url: str
    api_key: str
    auth_header: str
    auth_scheme: str = "header"
    catalog_mode: str = "full"
    api_secret: str = ""
    default_currency: str = ""
    static_query: tuple[tuple[str, str], ...] = ()

    @property
    def auth_prefix(self) -> str:
        return "Bearer " if self.auth_scheme == "bearer" else ""

    @property
    def static_query_dict(self) -> dict[str, str | int]:
        return dict(self.static_query)

    @property
    def secret_tokens(self) -> tuple[str, ...]:
        tokens: list[str] = []
        if self.api_key:
            tokens.append(self.api_key)
            if self.auth_prefix:
                tokens.append(f"{self.auth_prefix}{self.api_key}")
        if self.api_secret:
            tokens.append(self.api_secret)
        return tuple(tokens)


def effective_secrets(
    conn: SupplierConnection, extra_secrets: tuple[str, ...] = ()
) -> tuple[str, ...]:
    """Combine current connection secrets with all configured supplier secrets."""
    seen: dict[str, None] = {}
    for raw in (*conn.secret_tokens, *extra_secrets):
        token = str(raw or "").strip()
        if not token:
            continue
        seen[token] = None
        if token.lower().startswith("bearer "):
            bare = token[7:].strip()
            if bare:
                seen[bare] = None
        else:
            seen[f"Bearer {token}"] = None
        encoded = quote(token, safe="")
        if encoded and encoded != token:
            seen[encoded] = None
        encoded_plus = quote_plus(token)
        if encoded_plus and encoded_plus != token:
            seen[encoded_plus] = None
    return tuple(seen.keys())


@dataclass(frozen=True)
class UpstreamResponse:
    status: int = 0
    body: bytes = b""
    retry_after: str = ""
    error_code: str = ""


@dataclass(frozen=True)
class NormalizedSupplierItem:
    product_id: str
    source_index: int
    name: str
    description: str
    product_type: str
    price_amount: str
    price_currency: str
    stock_status: str
    available: int | None
    sold: int
    usd_equivalent_price: str | None = None
    secondary_price_amount: str | None = None
    secondary_price_currency: str = ""
    access_type: str = ""
    duration_days: int | None = None
    duration_label: str = ""
    min_quantity: int = 1
    max_quantity: int | None = None
    region: str = ""
    upstream_category: str = ""
    structured_warranty_days: int | None = None
    structured_warranty_minutes: int | None = None
    structured_warranty_type: str = ""
    structured_warranty_text: str = ""
    promotions: list[dict[str, Any]] = field(default_factory=list)
    purchase_requirements: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AdapterCatalogResult:
    items: list[NormalizedSupplierItem]
    catalog_mode: str
    is_complete: bool
    currency: str
    source_lang: str = ""
    pages_fetched: int = 1


@dataclass(frozen=True)
class WalletBalanceResult:
    amount: Decimal
    currency: str
    secondary_amount: Decimal | None = None
    secondary_currency: str = ""


class SupplierAdapterError(Exception):
    def __init__(
        self, code: str, *, wait_seconds: int | None = None, retry_after: str = "", status: int = 0
    ) -> None:
        self.code = code
        self.wait_seconds = wait_seconds
        self.retry_after = retry_after
        self.status = status
        super().__init__(code)


class FetchCallable(Protocol):
    def __call__(
        self,
        *,
        url: str,
        header_name: str,
        api_key: str,
        auth_prefix: str = "",
        auth_scheme: str = "",
        api_secret: str = "",
        query_params: dict[str, str | int] | None = None,
        timeout: float | None = None,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> UpstreamResponse: ...


class SupplierAdapter(Protocol):
    name: str
    default_catalog_mode: str

    def fetch_catalog(
        self,
        conn: SupplierConnection,
        *,
        fetcher: FetchCallable,
        deadline: float,
        all_secrets: tuple[str, ...] = (),
    ) -> AdapterCatalogResult: ...

    def fetch_balance(
        self,
        conn: SupplierConnection,
        *,
        fetcher: FetchCallable,
        deadline: float,
        all_secrets: tuple[str, ...] = (),
    ) -> WalletBalanceResult | None: ...


def validate_safe_text(value: str) -> str:
    """Reject NUL bytes and lone surrogates that PostgreSQL or UTF-8 encoders reject."""
    if "\x00" in value:
        raise SupplierAdapterError("invalid_payload")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise SupplierAdapterError("invalid_payload") from None
    return value


def _parse_json_int(raw: str) -> int:
    if len(raw) > 64:
        raise SupplierAdapterError("invalid_payload")
    return int(raw)


def _parse_json_float(raw: str) -> Decimal:
    if len(raw) > 64:
        raise SupplierAdapterError("invalid_payload")
    return Decimal(raw)


def _reject_json_constant(_raw: str) -> Any:
    raise SupplierAdapterError("invalid_payload")


def decode_json_strict(raw_body: bytes) -> Any:
    try:
        return json.loads(
            raw_body.decode("utf-8"),
            parse_int=_parse_json_int,
            parse_float=_parse_json_float,
            parse_constant=_reject_json_constant,
        )
    except UnicodeDecodeError, json.JSONDecodeError, InvalidOperation, ValueError, RecursionError:
        raise SupplierAdapterError("invalid_payload") from None


def string_contains_secret(text: str, secrets: tuple[str, ...]) -> bool:
    """Return True if `text` contains any secret raw or after bounded percent-decoding."""
    live = tuple(s for s in secrets if s)
    if not live or not text:
        return False
    if any(secret in text for secret in live):
        return True
    if "%" not in text and "+" not in text:
        return False
    seen: set[str] = {text}
    frontier: list[str] = [text]
    for _ in range(MAX_SECRET_DECODE_PASSES):
        next_frontier: list[str] = []
        for candidate in frontier:
            for decoded in (unquote(candidate), unquote_plus(candidate)):
                if decoded in seen:
                    continue
                if any(secret in decoded for secret in live):
                    return True
                seen.add(decoded)
                next_frontier.append(decoded)
                if len(seen) >= MAX_SECRET_DECODE_VARIANTS:
                    return False
        if not next_frontier:
            break
        frontier = next_frontier
    return False


def contains_secret(node: Any, secrets: tuple[str, ...]) -> bool:
    """Iteratively inspect decoded JSON values and keys before persistence or requests."""
    live = tuple(s for s in secrets if s)
    if not live:
        return False
    stack: list[tuple[Any, int]] = [(node, 0)]
    visited = 0
    while stack:
        current, depth = stack.pop()
        visited += 1
        if depth > 64 or visited > 250_000:
            raise SupplierAdapterError("invalid_payload")
        if isinstance(current, str):
            if string_contains_secret(current, live):
                return True
        elif isinstance(current, dict):
            for key, val in current.items():
                if isinstance(key, str) and string_contains_secret(key, live):
                    return True
                stack.append((val, depth + 1))
        elif isinstance(current, list):
            for item in current:
                stack.append((item, depth + 1))
    return False


def assert_no_secret_echo(node: Any, secrets: tuple[str, ...]) -> None:
    if contains_secret(node, secrets):
        raise SupplierAdapterError("secret_echoed")


def canonical_decimal_str(raw: Any, *, max_value: Decimal, max_places: int = 4) -> str:
    if isinstance(raw, bool) or raw is None:
        raise SupplierAdapterError("invalid_payload")
    if isinstance(raw, Decimal):
        val = raw
    elif isinstance(raw, int):
        val = Decimal(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > 64:
            raise SupplierAdapterError("invalid_payload")
        try:
            val = Decimal(text)
        except InvalidOperation:
            raise SupplierAdapterError("invalid_payload") from None
    else:
        raise SupplierAdapterError("invalid_payload")
    if not val.is_finite() or val < 0 or val > max_value:
        raise SupplierAdapterError("invalid_payload")
    sign, digits, exponent = val.as_tuple()
    if sign or not isinstance(exponent, int):
        raise SupplierAdapterError("invalid_payload")
    if not digits or all(d == 0 for d in digits):
        return "0"
    trimmed = list(digits)
    while trimmed and trimmed[-1] == 0:
        trimmed.pop()
        exponent += 1
    while len(trimmed) > 1 and trimmed[0] == 0:
        trimmed.pop(0)
    if -exponent > max_places:
        raise SupplierAdapterError("invalid_payload")
    rendered = format(Decimal((0, tuple(trimmed), exponent)), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def opt_nonneg_int(raw: Any, *, max_value: int = MAX_SOLD_OR_STOCK) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise SupplierAdapterError("invalid_payload")
    if raw < 0 or raw > max_value:
        raise SupplierAdapterError("invalid_payload")
    return raw


def clean_currency(raw: Any) -> str:
    if not isinstance(raw, str):
        raise SupplierAdapterError("invalid_payload")
    code = validate_safe_text(raw.strip().upper())
    if not _CURRENCY_RE.fullmatch(code):
        raise SupplierAdapterError("invalid_payload")
    return code


def _validate_single_shot_pagination_mapping(mapping: dict[str, Any], item_count: int) -> None:
    """Require any pagination metadata present on a single-shot feed to be typed and consistent."""
    for key in _CURSOR_KEYS:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if not isinstance(val, str):
            raise SupplierAdapterError("invalid_payload")
        if val.strip():
            raise SupplierAdapterError("incomplete_feed")

    for key in _NEXT_PAGE_KEYS:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if isinstance(val, bool) or not isinstance(val, int):
            raise SupplierAdapterError("invalid_payload")
        raise SupplierAdapterError("incomplete_feed")

    for key in _HAS_MORE_KEYS:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if not isinstance(val, bool):
            raise SupplierAdapterError("invalid_payload")
        if val is True:
            raise SupplierAdapterError("incomplete_feed")

    for key in _CURRENT_PAGE_KEYS:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise SupplierAdapterError("invalid_payload")
        if item_count > 0 and val != 1:
            raise SupplierAdapterError("incomplete_feed")
        if item_count == 0 and val not in (0, 1):
            raise SupplierAdapterError("incomplete_feed")

    for key in _TOTAL_PAGES_KEYS:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise SupplierAdapterError("invalid_payload")
        if item_count > 0 and val != 1:
            raise SupplierAdapterError("incomplete_feed")
        if item_count == 0 and val not in (0, 1):
            raise SupplierAdapterError("incomplete_feed")

    for key in _TOTAL_COUNT_KEYS:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise SupplierAdapterError("invalid_payload")
        if val != item_count:
            raise SupplierAdapterError("incomplete_feed")


def reject_unexpected_pagination(envelope: dict[str, Any], item_count: int) -> None:
    _validate_single_shot_pagination_mapping(envelope, item_count)
    if "pagination" in envelope and envelope["pagination"] is not None:
        if not isinstance(envelope["pagination"], dict):
            raise SupplierAdapterError("invalid_payload")
        _validate_single_shot_pagination_mapping(envelope["pagination"], item_count)
    if isinstance(envelope.get("meta"), dict):
        _validate_single_shot_pagination_mapping(envelope["meta"], item_count)


def remaining_timeout(deadline: float, *, cap: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0.1:
        raise SupplierAdapterError("timeout")
    return min(cap, remaining)


def fetch_checked(
    conn: SupplierConnection,
    *,
    fetcher: FetchCallable,
    url: str,
    deadline: float,
    timeout_cap: float = PER_REQUEST_TIMEOUT_SECONDS,
    query_params: dict[str, str | int] | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> bytes:
    timeout = remaining_timeout(deadline, cap=timeout_cap)
    extra_kwargs: dict[str, Any] = {}
    if conn.auth_scheme == "hmac_sha256":
        extra_kwargs["auth_scheme"] = conn.auth_scheme
        extra_kwargs["api_secret"] = conn.api_secret
    response = fetcher(
        url=url,
        header_name=conn.auth_header,
        api_key=conn.api_key,
        auth_prefix=conn.auth_prefix,
        query_params=query_params,
        timeout=timeout,
        max_bytes=max_bytes,
        **extra_kwargs,
    )
    if response.error_code:
        raise SupplierAdapterError(
            response.error_code,
            retry_after=response.retry_after,
            status=response.status,
        )
    return response.body


def whitelist_promotions(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 50:
        raise SupplierAdapterError("invalid_payload")
    out: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise SupplierAdapterError("invalid_payload")
        promo_type = entry.get("type")
        if not isinstance(promo_type, str) or not promo_type.strip() or len(promo_type) > 64:
            raise SupplierAdapterError("invalid_payload")
        item: dict[str, Any] = {"type": validate_safe_text(promo_type.strip())}
        if "minQty" in entry and entry["minQty"] is not None:
            item["min_qty"] = opt_nonneg_int(entry["minQty"])
        if "percent" in entry and entry["percent"] is not None:
            item["percent"] = canonical_decimal_str(entry["percent"], max_value=Decimal("100"))
        if "bonusQty" in entry and entry["bonusQty"] is not None:
            item["bonus_qty"] = opt_nonneg_int(entry["bonusQty"])
        if "unitUsdPrice" in entry and entry["unitUsdPrice"] is not None:
            item["unit_usd_price"] = canonical_decimal_str(
                entry["unitUsdPrice"], max_value=MAX_PRICE_USD
            )
        out.append(item)
    return out


def whitelist_requirements(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SupplierAdapterError("invalid_payload")
    out: dict[str, Any] = {}
    for src, dst in (
        ("customerEmail", "customer_email"),
        ("customerAccounts", "customer_accounts"),
        ("slotMonths", "slot_months"),
    ):
        if src in raw:
            if not isinstance(raw[src], bool):
                raise SupplierAdapterError("invalid_payload")
            if raw[src]:
                out[dst] = True
    if "quantityFixed" in raw and raw["quantityFixed"] is not None:
        qty = opt_nonneg_int(raw["quantityFixed"], max_value=10_000)
        if qty is None or qty < 1:
            raise SupplierAdapterError("invalid_payload")
        out["quantity_fixed"] = qty
    if "allowedMonths" in raw and raw["allowedMonths"] is not None:
        months = raw["allowedMonths"]
        if not isinstance(months, list) or len(months) > 36:
            raise SupplierAdapterError("invalid_payload")
        cleaned: list[int] = []
        for month in months:
            if isinstance(month, bool) or not isinstance(month, int) or not (1 <= month <= 120):
                raise SupplierAdapterError("invalid_payload")
            cleaned.append(month)
        out["allowed_months"] = cleaned
    return out


def duration_label_from_fields(duration_days: int | None, requirements: dict[str, Any]) -> str:
    if duration_days is not None and duration_days > 0:
        if duration_days >= 365 and duration_days % 365 == 0:
            return f"{duration_days // 365}y"
        if duration_days >= 30 and duration_days % 30 == 0:
            return f"{duration_days // 30}m"
        return f"{duration_days}d"
    allowed = requirements.get("allowed_months")
    if isinstance(allowed, list) and allowed:
        valid = [m for m in allowed if isinstance(m, int) and not isinstance(m, bool) and m > 0]
        if valid:
            if len(valid) == 1:
                return f"{valid[0]}m"
            return f"{min(valid)}-{max(valid)}m"
    return ""


def verify_items_json_safe(items: list[NormalizedSupplierItem], secrets: tuple[str, ...]) -> None:
    if len(items) > MAX_ITEMS_PER_SUPPLIER:
        raise SupplierAdapterError("invalid_payload")
    payload = [
        {
            "product_id": it.product_id,
            "name": it.name,
            "description": it.description,
            "promotions": it.promotions,
            "purchase_requirements": it.purchase_requirements,
            "upstream_category": it.upstream_category,
            "region": it.region,
            "structured_warranty_text": it.structured_warranty_text,
        }
        for it in items
    ]
    assert_no_secret_echo(payload, secrets)
    try:
        serialized = json.dumps(payload, allow_nan=False)
    except TypeError, ValueError:
        raise SupplierAdapterError("invalid_payload") from None
    live = tuple(s for s in secrets if s)
    if string_contains_secret(serialized, live):
        raise SupplierAdapterError("secret_echoed")
