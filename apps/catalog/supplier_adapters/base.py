"""Shared types, validation primitives, and bounded transport helpers for supplier adapters.

Adapter modules are named strictly by wire format, never by vendor brand,
domain, or endpoint path; real endpoints and credentials live only in `.env`.
"""

from __future__ import annotations

import html
import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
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
MAX_NAME_LENGTH = 500
MAX_DESCRIPTION_LENGTH = 20_000
STORED_PRICE_STEP = Decimal("0.0001")
# What a service answers while it is overloaded or restarting. It is asked again after these waits.
RETRY_STATUSES = frozenset({500, 502, 503, 504, *range(520, 525)})
RETRY_WAITS = (1.0, 3.0)

_CURRENCY_RE = re.compile(r"^[A-Z0-9]{2,12}$")
# No character has a number this long, and past 4,300 digits Python refuses to read one.
_NO_CHARACTER_RE = re.compile(r"&#[0-9]{9,};?")
_CURSOR_KEYS = ("nextCursor", "next_cursor", "nextUrl", "next_url", "nextPageUrl", "next_page_url")
_URL_CONTINUATION_KEYS = ("nextUrl", "next_url", "nextPageUrl", "next_page_url")
_NEXT_PAGE_KEYS = ("nextPage", "next_page")
_CURRENT_PAGE_KEYS = ("page", "currentPage", "current_page")
_OFFSET_KEYS = ("offset", "skip")
_HAS_MORE_KEYS = ("hasMore", "has_more", "hasNext", "has_next")
_TOTAL_PAGES_KEYS = ("totalPages", "total_pages", "last_page", "lastPage", "pages")
_TOTAL_COUNT_KEYS = ("total", "totalCount", "total_count", "total_products", "count")
_CHILD_COUNT_KEYS = (
    "variants_count",
    "variant_count",
    "total_variants",
    "plans_count",
    "plan_count",
    "total_plans",
)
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
    # Which kind of failure it was, as a short code of our own.
    detail: str = ""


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
    # Products that are on the list and could not be read, and the ids that are known of them.
    skipped: int = 0
    unread_ids: frozenset[str] = frozenset()
    # Products listed as sold out without a price.
    sold_out_ids: frozenset[str] = frozenset()
    # Something else is missing that nobody can name, so a stored product that is not here may
    # still be on the supplier's list.
    has_gaps: bool = False


@dataclass(frozen=True)
class WalletBalanceResult:
    amount: Decimal
    currency: str
    secondary_amount: Decimal | None = None
    secondary_currency: str = ""


class SupplierAdapterError(Exception):
    """``detail`` says what exactly went wrong in short codes of our own ("http:503",
    "field:price"), never in words of the answer: it is saved and shown."""

    def __init__(
        self,
        code: str,
        *,
        detail: str = "",
        wait_seconds: int | None = None,
        retry_after: str = "",
        status: int = 0,
    ) -> None:
        self.code = code
        self.detail = detail
        self.wait_seconds = wait_seconds
        self.retry_after = retry_after
        self.status = status
        super().__init__(code)


class UnreadableItem(SupplierAdapterError):
    """One product without a usable id, name or price. It is left out and the list is kept.

    ``is_group`` is an entry that holds several products, none of which can be named, and
    ``is_sold_out`` one whose price is missing because nobody can buy it now.
    """

    def __init__(
        self,
        field_name: str,
        product_id: str = "",
        *,
        is_group: bool = False,
        is_sold_out: bool = False,
    ) -> None:
        super().__init__("invalid_payload", detail=f"field:{field_name}")
        self.product_id = product_id
        self.is_group = is_group
        self.is_sold_out = is_sold_out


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


def decode_json_strict(raw_body: bytes) -> Any:
    text = ""
    try:
        # Also knows a byte order mark and UTF-16, which some shop programs send.
        text = raw_body.decode(json.detect_encoding(raw_body))
        payload = json.loads(
            text,
            parse_int=_parse_json_int,
            parse_float=_parse_json_float,
            # NaN and Infinity stay text, so the field that holds one is unusable and no other.
            parse_constant=str,
        )
    except UnicodeDecodeError, json.JSONDecodeError, InvalidOperation, ValueError, RecursionError:
        detail = "html" if text.lstrip().startswith("<") else "not_json"
        raise SupplierAdapterError("invalid_payload", detail=detail) from None
    if _says_no(payload):
        raise SupplierAdapterError("invalid_payload", detail="not_success")
    return payload


def _says_no(payload: Any) -> bool:
    """Some services refuse with status 200, and an empty list beside the refusal is no news of
    what is in stock."""
    if not isinstance(payload, dict):
        return False
    if False in (payload.get("success"), payload.get("ok")):
        return True
    # Beside a list with products an error is a remark on them.
    fields = [*payload.values()]
    for value in payload.values():
        fields += value.values() if isinstance(value, dict) else ()
    return bool(payload.get("error")) and not any(entry_list(value) for value in fields)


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


def parse_amount(raw: Any, *, max_value: Decimal) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (Decimal, int, str)):
        raise SupplierAdapterError("invalid_payload")
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw or len(raw) > 64:
            raise SupplierAdapterError("invalid_payload")
    try:
        val = Decimal(raw)
    except InvalidOperation:
        raise SupplierAdapterError("invalid_payload") from None
    if not val.is_finite() or val < 0 or val > max_value:
        raise SupplierAdapterError("invalid_payload")
    return val


def canonical_decimal_str(raw: Any, *, max_value: Decimal, max_places: int = 4) -> str:
    sign, digits, exponent = parse_amount(raw, max_value=max_value).as_tuple()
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


def price_str(raw: Any, *, max_value: Decimal) -> str:
    """A price as it is stored, with more decimals than that rounded half up."""
    val = parse_amount(raw, max_value=max_value)
    rounded = val.quantize(STORED_PRICE_STEP, rounding=ROUND_HALF_UP)
    if val and not rounded:
        # Too small to store, and a price of nothing would sell it for free.
        raise SupplierAdapterError("invalid_payload")
    return canonical_decimal_str(rounded, max_value=max_value)


def opt_price_str(raw: Any, *, max_value: Decimal) -> str | None:
    """A price beside the one that counts: without a usable one there is none."""
    try:
        return price_str(raw, max_value=max_value)
    except SupplierAdapterError:
        return None


def loose_int(raw: Any) -> int | None:
    """A whole number, also when it was sent as "12" or 12.0. Anything else is None."""
    if isinstance(raw, bool) or not isinstance(raw, (Decimal, int, str)):
        return None
    if isinstance(raw, str) and len(raw) > 64:
        return None
    try:
        val = Decimal(raw)
    except InvalidOperation:
        return None
    if not val.is_finite() or val != val.to_integral_value():
        return None
    # Bounded before the conversion, which would write out every digit of 1E+999999.
    return int(max(Decimal(-(10**15)), min(Decimal(10**15), val)))


# The fields of one product. Only its id, name and price are required; the others are read as far
# as they can be, and one that cannot be used never costs the product or the list.


def read_count[Default: (int, None)](
    raw: Any, *, default: Default, least: int = 0
) -> int | Default:
    val = loose_int(raw)
    return default if val is None or val < least else min(val, MAX_SOLD_OR_STOCK)


def read_span(raw: Any, *, most: int) -> int | None:
    """A length of time in whole units, None where it is missing or cannot be right."""
    val = loose_int(raw)
    return val if val is not None and 0 <= val <= most else None


def read_stock(raw: Any, *, minus_one: str = "unknown") -> tuple[str, int | None]:
    """What a stock field says. ``minus_one`` is what -1 means in this wire format."""
    if isinstance(raw, bool):
        return ("in_stock", None) if raw else ("out_of_stock", 0)
    val = loose_int(raw)
    if val is None:
        return "unknown", None
    if val == -1:
        return minus_one, None
    if val <= 0:
        return "out_of_stock", 0
    return "in_stock", min(val, MAX_SOLD_OR_STOCK)


def read_text(raw: Any, *, most: int | None = None) -> str:
    """Text that can be stored: cut to its length, without the characters PostgreSQL refuses."""
    if not isinstance(raw, str):
        return ""
    return raw[:most].replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")


def unescape_html(text: str) -> str:
    return html.unescape(_NO_CHARACTER_RE.sub("", text))


def read_id(raw: Any) -> str:
    """An id exactly as it was sent, or nothing: a changed or cut id would be another product."""
    if isinstance(raw, str):
        text = raw.strip()
        return text if text == read_text(text, most=128) else ""
    if isinstance(raw, Decimal):
        raw = loose_int(raw)
    return str(raw) if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else ""


class CatalogItems:
    """The products of one list as they are read, and what had to be left out of it."""

    def __init__(self) -> None:
        self._items: dict[str, NormalizedSupplierItem] = {}
        self._page_of: dict[str, int] = {}
        self._unread_ids: set[str] = set()
        self._sold_out_ids: set[str] = set()
        self._disputed_ids: set[str] = set()
        self._reasons: Counter[str] = Counter()
        self._has_gaps = False

    def __len__(self) -> int:
        """Every product of the list, read or not."""
        return len(self._items) + len(self._sold_out_ids) + self.skipped

    @property
    def skipped(self) -> int:
        return self._reasons.total()

    def add(self, entry: NormalizedSupplierItem | UnreadableItem, *, page: int = 1) -> None:
        if isinstance(entry, UnreadableItem) and entry.is_sold_out:
            self._sold_out_ids.add(entry.product_id)
            return
        if isinstance(entry, UnreadableItem):
            self._reasons[entry.detail] += 1
            self._has_gaps |= entry.is_group
            if entry.product_id:
                self._unread_ids.add(entry.product_id)
            return
        key = entry.product_id
        known = self._items.get(key)
        if key in self._disputed_ids:
            self._reasons["field:id"] += 1
        elif known is None:
            self._items[key] = entry
            self._page_of[key] = page
            if len(self._items) > MAX_ITEMS_PER_SUPPLIER:
                raise SupplierAdapterError("invalid_payload", detail="too_large")
        elif _as_sold(known) != _as_sold(entry):
            # Two products under one id: nobody can say which of them the id stands for.
            del self._items[key]
            self._disputed_ids.add(key)
            self._reasons["field:id"] += 2
        elif self._page_of[key] != page:
            self.note_repeat()

    @property
    def repeats(self) -> int:
        return self._reasons["repeated"]

    def note_repeat(self) -> None:
        """A later page brought again what an earlier one had. The service's order moved between
        the two, so another product may have slipped through and is counted as not read."""
        self._reasons["repeated"] += 1
        self._has_gaps = True

    def result(
        self,
        *,
        catalog_mode: str,
        default_currency: str,
        secrets: tuple[str, ...],
        source_lang: str = "",
        pages_fetched: int = 1,
    ) -> AdapterCatalogResult:
        """The list, unless too little of it could be read to stand for it."""
        items = list(self._items.values())
        unread = self._unread_ids | self._disputed_ids
        if not len(self) and catalog_mode != "in_stock_only":
            raise SupplierAdapterError("empty_feed")
        if self.skipped and (not items or self.skipped > max(1, len(self) // 5)):
            reason = self._reasons.most_common(1)[0][0]
            raise SupplierAdapterError(
                "incomplete_feed" if reason == "repeated" else "invalid_payload",
                detail=f"skipped:{self.skipped}/{len(self)} {reason}",
            )
        verify_items_json_safe(items, secrets)
        currencies = {item.price_currency for item in items} or {default_currency}
        return AdapterCatalogResult(
            items=items,
            catalog_mode=catalog_mode,
            is_complete=True,
            currency=currencies.pop() if len(currencies) == 1 else "MIXED",
            source_lang=source_lang,
            pages_fetched=pages_fetched,
            skipped=self.skipped,
            unread_ids=frozenset(unread - self._items.keys()),
            sold_out_ids=frozenset(self._sold_out_ids - self._items.keys() - unread),
            has_gaps=self._has_gaps,
        )


def _as_sold(item: NormalizedSupplierItem) -> NormalizedSupplierItem:
    """What makes two entries one product: all but its place, its group and how many it sold."""
    return replace(item, source_index=0, upstream_category="", sold=0)


def clean_currency(raw: Any) -> str:
    if not isinstance(raw, str):
        raise SupplierAdapterError("invalid_payload", detail="field:currency")
    code = validate_safe_text(raw.strip().upper())
    if not _CURRENCY_RE.fullmatch(code):
        raise SupplierAdapterError("invalid_payload", detail="field:currency")
    return code


def entry_list(raw: Any) -> list[Any] | None:
    """The list a field holds. PHP writes one it has filtered as {"0": ..., "2": ...}."""
    if isinstance(raw, dict) and raw and all(key.isdigit() for key in raw):
        return list(raw.values())
    return raw if isinstance(raw, list) else None


def no_list() -> SupplierAdapterError:
    return SupplierAdapterError("invalid_payload", detail="no_list")


def _validate_single_shot_pagination_mapping(
    mapping: dict[str, Any], item_count: int, product_count: int
) -> None:
    """Require any pagination metadata present on a single-shot feed to be typed and consistent.

    A total may count the entries or, where some of them are groups, the products in them.
    """
    for key in _CURSOR_KEYS:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if not isinstance(val, str):
            raise SupplierAdapterError("invalid_payload", detail="paging")
        if val.strip():
            raise SupplierAdapterError("incomplete_feed", detail="paging")

    counts = {
        key: _paging_int(mapping[key])
        for key in (
            *_NEXT_PAGE_KEYS,
            *_CURRENT_PAGE_KEYS,
            *_OFFSET_KEYS,
            *_TOTAL_PAGES_KEYS,
            *_TOTAL_COUNT_KEYS,
        )
        if mapping.get(key) is not None
    }
    if any(key in counts for key in _NEXT_PAGE_KEYS):
        raise SupplierAdapterError("incomplete_feed", detail="paging")

    for key in _HAS_MORE_KEYS:
        if mapping.get(key) is not None and _paging_bool(mapping[key]):
            raise SupplierAdapterError("incomplete_feed", detail="paging")

    # The first page is 1, or 0 for a service that counts from zero.
    if any(counts.get(key, 0) not in (0, 1) for key in _CURRENT_PAGE_KEYS):
        raise SupplierAdapterError("incomplete_feed", detail="paging")
    if any(counts.get(key, 0) != 0 for key in _OFFSET_KEYS):
        raise SupplierAdapterError("incomplete_feed", detail="paging")
    only_page = (1,) if item_count else (0, 1)
    if any(counts.get(key, 1) not in only_page for key in _TOTAL_PAGES_KEYS):
        raise SupplierAdapterError("incomplete_feed", detail="paging")
    if any(
        counts.get(key, item_count) not in (item_count, product_count) for key in _TOTAL_COUNT_KEYS
    ):
        raise SupplierAdapterError("incomplete_feed", detail="count")


def _paging_int(raw: Any) -> int:
    val = loose_int(raw)
    if val is None or val < 0:
        raise SupplierAdapterError("invalid_payload", detail="paging")
    return val


def _paging_bool(raw: Any) -> bool:
    if isinstance(raw, str):
        raw = {"true": True, "false": False}.get(raw.strip().lower())
    if isinstance(raw, (bool, int)) and raw in (0, 1):
        return bool(raw)
    raise SupplierAdapterError("invalid_payload", detail="paging")


def collect_metadata_nodes(container: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """Return a container and its non-null `pagination`/`meta` mappings without merging keys."""
    nodes: list[dict[str, Any]] = [container]
    for subkey in ("pagination", "meta"):
        # An empty mapping is an empty list in the JSON of PHP.
        if sub := container.get(subkey):
            if not isinstance(sub, dict):
                raise SupplierAdapterError("invalid_payload", detail="paging")
            nodes.append(sub)
    return tuple(nodes)


def extract_opt_bool(nodes: tuple[dict[str, Any], ...], *keys: str) -> bool | None:
    """Inspect every present boolean alias key across all metadata nodes; fail closed on conflict."""
    found = {_paging_bool(node[key]) for node in nodes for key in keys if node.get(key) is not None}
    if len(found) > 1:
        raise SupplierAdapterError("incomplete_feed", detail="paging")
    return found.pop() if found else None


def extract_opt_cursor(nodes: tuple[dict[str, Any], ...]) -> tuple[bool, bool, str]:
    """Inspect cursor keys across all metadata nodes and reject unsupported URL continuations."""
    present: list[tuple[bool, str]] = []
    for node in nodes:
        for url_key in _URL_CONTINUATION_KEYS:
            if url_key in node and node[url_key] is not None:
                url_val = node[url_key]
                if not isinstance(url_val, str):
                    raise SupplierAdapterError("invalid_payload", detail="paging")
                if url_val.strip():
                    raise SupplierAdapterError("incomplete_feed", detail="paging")
        for key in ("next_cursor", "nextCursor"):
            if key in node:
                val = node[key]
                if val is None:
                    present.append((True, ""))
                    continue
                if not isinstance(val, str) or len(val) > 256:
                    raise SupplierAdapterError("invalid_payload", detail="paging")
                present.append((False, validate_safe_text(val.strip())))
    if not present:
        return False, False, ""
    if len(set(present)) > 1:
        raise SupplierAdapterError("incomplete_feed", detail="paging")
    is_null, cursor = present[0]
    return True, is_null, cursor


def extract_opt_int(nodes: tuple[dict[str, Any], ...], *keys: str) -> int | None:
    """Inspect every present integer alias key across all metadata nodes; fail closed on conflict."""
    found: list[int] = []
    for node in nodes:
        for key in keys:
            if key in node and node[key] is not None:
                found.append(_paging_int(node[key]))
    if not found:
        return None
    if len(set(found)) > 1:
        raise SupplierAdapterError("incomplete_feed", detail="paging")
    return found[0]


def extract_opt_currency(nodes: tuple[dict[str, Any], ...]) -> str:
    """Inspect string currency defaults across metadata nodes; fail closed on conflict."""
    found: list[str] = []
    for node in nodes:
        raw = node.get("currency")
        if isinstance(raw, str) and raw.strip():
            found.append(clean_currency(raw))
    if not found:
        return ""
    if len(set(found)) > 1:
        raise SupplierAdapterError("invalid_payload", detail="field:currency")
    return found[0]


def reject_unexpected_pagination(
    envelope: dict[str, Any], item_count: int, product_count: int | None = None
) -> None:
    for node in collect_metadata_nodes(envelope):
        _validate_single_shot_pagination_mapping(
            node, item_count, item_count if product_count is None else product_count
        )


def reject_incomplete_child_list(container: dict[str, Any], child_count: int) -> None:
    """Reject pagination signals or mismatched explicit counts on nested variant/plan lists."""
    reject_unexpected_pagination(container, child_count)
    nodes = collect_metadata_nodes(container)
    if extract_opt_bool(nodes, *_HAS_MORE_KEYS) is True:
        raise SupplierAdapterError("incomplete_feed", detail="paging")
    _present, _is_null, next_cursor = extract_opt_cursor(nodes)
    if next_cursor:
        raise SupplierAdapterError("incomplete_feed", detail="paging")
    if extract_opt_int(nodes, *_NEXT_PAGE_KEYS) is not None:
        raise SupplierAdapterError("incomplete_feed", detail="paging")
    current_page = extract_opt_int(nodes, *_CURRENT_PAGE_KEYS)
    if current_page is not None:
        if current_page not in (0, 1):
            raise SupplierAdapterError("incomplete_feed", detail="paging")
    offset_val = extract_opt_int(nodes, *_OFFSET_KEYS)
    if offset_val is not None and offset_val != 0:
        raise SupplierAdapterError("incomplete_feed", detail="paging")
    total_pages = extract_opt_int(nodes, *_TOTAL_PAGES_KEYS)
    if total_pages is not None:
        if child_count > 0 and total_pages != 1:
            raise SupplierAdapterError("incomplete_feed", detail="paging")
        if child_count == 0 and total_pages not in (0, 1):
            raise SupplierAdapterError("incomplete_feed", detail="paging")
    child_total = extract_opt_int(nodes, *_TOTAL_COUNT_KEYS, *_CHILD_COUNT_KEYS)
    if child_total is not None and child_total != child_count:
        raise SupplierAdapterError("incomplete_feed", detail="count")


def remaining_timeout(deadline: float, *, cap: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0.1:
        raise SupplierAdapterError("timeout", detail="timeout")
    return min(cap, remaining)


def pause(seconds: float) -> None:
    """The wait before a request is sent again; tests put their own clock here."""
    time.sleep(seconds)


def _may_answer_next_time(response: UpstreamResponse) -> bool:
    """The connection failed or the service itself did. An answer of any other kind is final."""
    return (
        response.status in RETRY_STATUSES
        or (response.status == 0 and response.error_code in {"upstream_error", "timeout"})
        or response.detail == "cut"
    )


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
    """One answer of a supplier, asked for again while it may still come within the deadline.

    A timeout takes more than half of the deadline, so there is room for one more try after it.
    """
    extra_kwargs: dict[str, Any] = {}
    if conn.auth_scheme == "hmac_sha256":
        extra_kwargs["auth_scheme"] = conn.auth_scheme
        extra_kwargs["api_secret"] = conn.api_secret
    waits = list(RETRY_WAITS)
    while True:
        response = fetcher(
            url=url,
            header_name=conn.auth_header,
            api_key=conn.api_key,
            auth_prefix=conn.auth_prefix,
            query_params=query_params,
            timeout=remaining_timeout(deadline, cap=timeout_cap),
            max_bytes=max_bytes,
            **extra_kwargs,
        )
        if not response.error_code:
            return response.body
        if (
            not waits
            or not _may_answer_next_time(response)
            or deadline - time.monotonic() <= waits[0] + 1
        ):
            detail = response.detail or (f"http:{response.status}" if response.status else "")
            raise SupplierAdapterError(
                response.error_code,
                detail=detail,
                retry_after=response.retry_after,
                status=response.status,
            )
        pause(waits.pop(0))


def whitelist_promotions(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for entry in raw[:50] if isinstance(raw, list) else []:
        promo_type = read_text(entry.get("type"), most=64) if isinstance(entry, dict) else ""
        if not promo_type.strip():
            continue
        item: dict[str, Any] = {"type": promo_type.strip()}
        for source, stored in (("minQty", "min_qty"), ("bonusQty", "bonus_qty")):
            if (count := read_count(entry.get(source), default=None)) is not None:
                item[stored] = count
        for source, stored, most in (
            ("percent", "percent", Decimal("100")),
            ("unitUsdPrice", "unit_usd_price", MAX_PRICE_USD),
        ):
            if (amount := opt_price_str(entry.get(source), max_value=most)) is not None:
                item[stored] = amount
        out.append(item)
    return out


def whitelist_requirements(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for src, dst in (
        ("customerEmail", "customer_email"),
        ("customerAccounts", "customer_accounts"),
        ("slotMonths", "slot_months"),
    ):
        if raw.get(src) is True:
            out[dst] = True
    fixed = read_count(raw.get("quantityFixed"), default=None, least=1)
    if fixed is not None:
        out["quantity_fixed"] = fixed
    months = raw.get("allowedMonths")
    if isinstance(months, list):
        counts = [read_count(month, default=0) for month in months[:36]]
        out["allowed_months"] = [month for month in counts if 1 <= month <= 120]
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
        raise SupplierAdapterError("invalid_payload", detail="too_large")
    payload = [
        {
            "product_id": it.product_id,
            "name": it.name,
            "description": it.description,
            "product_type": it.product_type,
            "access_type": it.access_type,
            "duration_label": it.duration_label,
            "structured_warranty_type": it.structured_warranty_type,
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
