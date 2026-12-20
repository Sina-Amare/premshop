"""Shared item and balance normalizers for generic structured JSON supplier feeds."""

from __future__ import annotations

import html
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from apps.catalog.supplier_adapters.base import (
    BALANCE_FETCH_TIMEOUT_SECONDS,
    MAX_PRICE_AMOUNT,
    MAX_PRICE_USD,
    MAX_SOLD_OR_STOCK,
    USD_EQUIVALENT_CURRENCIES,
    FetchCallable,
    NormalizedSupplierItem,
    SupplierAdapterError,
    SupplierConnection,
    WalletBalanceResult,
    assert_no_secret_echo,
    canonical_decimal_str,
    clean_currency,
    decode_json_strict,
    duration_label_from_fields,
    effective_secrets,
    fetch_checked,
    opt_nonneg_int,
    reject_incomplete_child_list,
    validate_safe_text,
)

_BLOCK_BREAK_RE = re.compile(r"(?:<br\s*/?>|</(?:p|div|li|blockquote)>)", re.I)
_ANY_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_NEWLINES_RE = re.compile(r"\n{3,}")
_MULTI_SPACES_RE = re.compile(r"[ \t]{2,}")

_PRODUCT_TYPE_MAP: dict[str, str] = {
    "instant": "account",
    "auto": "account",
    "automatic": "account",
    "stock": "account",
    "digital_product": "account",
    "activation": "manual",
    "digital_service": "manual",
    "license_key": "code",
    "cdk": "code",
    "coupon": "code",
}


def clean_markup_text(raw: str, *, single_line: bool = False) -> str:
    """Strip inline HTML/Telegram display tags while keeping plain readable text."""
    text = validate_safe_text(raw)
    if "<" in text or "&" in text:
        text = _BLOCK_BREAK_RE.sub("\n", text)
        text = _ANY_TAG_RE.sub("", text)
        text = html.unescape(text)
    if single_line:
        return " ".join(text.split())
    lines = [
        _MULTI_SPACES_RE.sub(" ", ln).strip() for ln in text.replace("\r\n", "\n").splitlines()
    ]
    joined = "\n".join(lines).strip()
    return _MULTI_NEWLINES_RE.sub("\n\n", joined)


def is_synthetic_test_item(raw: Any) -> bool:
    """True for explicit API sandbox/test sentinel rows that are not commercial offers."""
    if not isinstance(raw, dict):
        return False
    return raw.get("api_test") is True or raw.get("is_test") is True


def _quantize_4(raw: Any, *, max_value: Decimal) -> str:
    """Parse up to 6 fractional digits and normalize to at most 4 decimal places."""
    text = canonical_decimal_str(raw, max_value=max_value, max_places=6)
    val = Decimal(text)
    exp = val.as_tuple().exponent
    if isinstance(exp, int) and exp < -4:
        val = val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        rendered = format(val, "f").rstrip("0").rstrip(".")
        return rendered or "0"
    return text


def _extract_id(raw: dict[str, Any]) -> str:
    for key in ("variant_id", "productSlug", "id", "product_id", "sku", "inventory_id"):
        val = raw.get(key)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, int):
            if val < 0:
                raise SupplierAdapterError("invalid_payload")
            return str(val)
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and len(cleaned) <= 128:
                return validate_safe_text(cleaned)
    raise SupplierAdapterError("invalid_payload")


def _extract_name(raw: dict[str, Any], *, parent_name: str = "") -> str:
    chosen = ""
    for key in ("name_en", "name", "title", "display_name", "variant_name"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            chosen = clean_markup_text(val, single_line=True)
            if chosen:
                break
    if not chosen and parent_name:
        chosen = clean_markup_text(parent_name, single_line=True)
    if not chosen or len(chosen) > 500:
        raise SupplierAdapterError("invalid_payload")
    return chosen


def _extract_description(raw: dict[str, Any]) -> str:
    base = ""
    for key in ("description_en", "description", "note", "short_description"):
        val = raw.get(key)
        if val is None:
            continue
        if not isinstance(val, str):
            raise SupplierAdapterError("invalid_payload")
        if len(val) > 20_000:
            raise SupplierAdapterError("invalid_payload")
        cleaned = clean_markup_text(val)
        if cleaned:
            base = cleaned
            break
    instr = raw.get("instructions")
    extra = ""
    if isinstance(instr, str) and instr.strip():
        if len(instr) > 10_000:
            raise SupplierAdapterError("invalid_payload")
        extra = clean_markup_text(instr)
    elif isinstance(instr, list):
        parts = [
            clean_markup_text(entry, single_line=True)
            for entry in instr[:40]
            if isinstance(entry, str) and entry.strip()
        ]
        extra = "\n".join(parts)
    if extra and extra not in base:
        combined = f"{base}\n\n{extra}" if base else extra
        return combined[:20_000]
    return base[:20_000]


def _extract_category(raw: dict[str, Any], *, parent_category: str = "") -> str:
    raw_cat = raw.get("category")
    if isinstance(raw_cat, dict):
        for key in ("name_en", "name", "title", "label"):
            val = raw_cat.get(key)
            if isinstance(val, str) and val.strip():
                return clean_markup_text(val, single_line=True)[:120]
    elif isinstance(raw_cat, str) and raw_cat.strip():
        return clean_markup_text(raw_cat, single_line=True)[:120]
    for key in (
        "category_title",
        "category_name",
        "category_label",
        "product_name",
        "group_name",
        "group",
    ):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return clean_markup_text(val, single_line=True)[:120]
    if parent_category:
        return clean_markup_text(parent_category, single_line=True)[:120]
    return ""


def extract_exchange_rate(
    nodes: tuple[dict[str, Any], ...],
) -> tuple[str, str, Decimal] | None:
    """Validate optional envelope `exchange_rate` (`base`, `quote`, `rate`) across metadata nodes."""
    found: list[tuple[str, str, Decimal]] = []
    for node in nodes:
        if "exchange_rate" not in node or node["exchange_rate"] is None:
            continue
        raw_er = node["exchange_rate"]
        if not isinstance(raw_er, dict):
            raise SupplierAdapterError("invalid_payload")
        base = clean_currency(raw_er.get("base"))
        quote = clean_currency(raw_er.get("quote"))
        rate_str = canonical_decimal_str(
            raw_er.get("rate"), max_value=MAX_PRICE_AMOUNT, max_places=18
        )
        rate = Decimal(rate_str)
        if rate <= 0:
            raise SupplierAdapterError("invalid_payload")
        found.append((base, quote, rate))
    if not found:
        return None
    if len(set(found)) > 1:
        raise SupplierAdapterError("invalid_payload")
    return found[0]


def _convert_usd_via_exchange_rate(
    amount: Decimal, currency: str, exchange_rate: tuple[str, str, Decimal] | None
) -> str | None:
    if exchange_rate is None or currency in USD_EQUIVALENT_CURRENCIES:
        return None
    base, quote, rate = exchange_rate
    try:
        if base in USD_EQUIVALENT_CURRENCIES and quote == currency:
            raw_converted = amount / rate
        elif quote in USD_EQUIVALENT_CURRENCIES and base == currency:
            raw_converted = amount * rate
        else:
            return None
        if not raw_converted.is_finite() or raw_converted < 0 or raw_converted > MAX_PRICE_USD:
            raise SupplierAdapterError("invalid_payload")
        converted = raw_converted.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    except ArithmeticError, InvalidOperation:
        raise SupplierAdapterError("invalid_payload") from None
    return _quantize_4(converted, max_value=MAX_PRICE_USD)


def _non_usd_currency_from_map(raw_currency: Any) -> str:
    if not isinstance(raw_currency, dict):
        return ""
    for key, val in raw_currency.items():
        # Prefer explicit currency codes in values (e.g. {"local": "VND"}); fall back
        # to the key only when the value is a symbol or non-code (e.g. {"vnd": "₫"}).
        val_cur = ""
        if isinstance(val, str) and val.strip():
            try:
                val_cur = clean_currency(val.strip())
            except SupplierAdapterError:
                val_cur = ""
        if val_cur:
            if val_cur not in USD_EQUIVALENT_CURRENCIES:
                return val_cur
            continue
        if isinstance(key, str) and key.strip():
            try:
                key_cur = clean_currency(key.strip())
            except SupplierAdapterError:
                continue
            if key_cur not in USD_EQUIVALENT_CURRENCIES:
                return key_cur
    return ""


def _resolve_prices(
    raw: dict[str, Any],
    *,
    default_currency: str,
    exchange_rate: tuple[str, str, Decimal] | None = None,
) -> tuple[str, str, str | None, str | None, str]:
    """Return (price_amount, price_currency, usd_equiv, secondary_amount, secondary_currency)."""
    fallback_cur = default_currency or "USD"
    usd_equiv: str | None = None
    secondary_amount: str | None = None
    secondary_currency = ""

    # 1. Nested `prices` currency map (e.g. {"usd": 0.84, "vnd": 21800} or {"vnd": 9500}).
    raw_prices = raw.get("prices")
    if isinstance(raw_prices, dict) and raw_prices:
        norm_map: dict[str, str] = {}
        for cur_key, amount_val in raw_prices.items():
            if amount_val is None or isinstance(amount_val, bool):
                continue
            cur = clean_currency(str(cur_key))
            cap = MAX_PRICE_USD if cur in USD_EQUIVALENT_CURRENCIES else MAX_PRICE_AMOUNT
            norm_map[cur] = _quantize_4(amount_val, max_value=cap)
        if norm_map:
            usd_cur = next((c for c in ("USDT", "USD") if c in norm_map), None)
            if usd_cur is not None:
                price_amount = norm_map[usd_cur]
                price_currency = usd_cur
                usd_equiv = price_amount
                other = next((c for c in norm_map if c != usd_cur), None)
                if other is not None:
                    secondary_amount = norm_map[other]
                    secondary_currency = other
                return (
                    price_amount,
                    price_currency,
                    usd_equiv,
                    secondary_amount,
                    secondary_currency,
                )
            first_cur = next(iter(norm_map))
            return norm_map[first_cur], first_cur, None, None, ""

    # 2. Explicit USD/USDT price fields (dual-currency or USD-native feeds).
    raw_usdt_cur = "USDT"
    raw_usdt: Any = None
    for key, cur_label in (
        ("your_price_usdt", "USDT"),
        ("shop_price_usdt", "USDT"),
        ("price_usdt", "USDT"),
        ("price_usd", "USD"),
    ):
        if raw.get(key) is not None:
            raw_usdt = raw[key]
            raw_usdt_cur = cur_label
            break
    if raw_usdt is not None:
        usd_equiv = _quantize_4(raw_usdt, max_value=MAX_PRICE_USD)

    # Raw item currency (only when string; some APIs send a dict {"usdt": ..., "vnd": ...}).
    item_cur = (
        clean_currency(raw["currency"])
        if isinstance(raw.get("currency"), str) and raw["currency"].strip()
        else ""
    )

    # 3. Minor-unit price (`unit_price_minor`).
    if raw.get("unit_price_minor") is not None:
        cur = item_cur or fallback_cur
        minor_int = opt_nonneg_int(raw["unit_price_minor"], max_value=10**12)
        if minor_int is None:
            raise SupplierAdapterError("invalid_payload")
        major = Decimal(minor_int) / Decimal("100")
        cap = MAX_PRICE_USD if cur in USD_EQUIVALENT_CURRENCIES else MAX_PRICE_AMOUNT
        price_amount = _quantize_4(major, max_value=cap)
        if cur in USD_EQUIVALENT_CURRENCIES and usd_equiv is None:
            usd_equiv = price_amount
        return price_amount, cur, usd_equiv, secondary_amount, secondary_currency

    # 4. Dual USD/USDT + local price (e.g. price_usdt + price_rub, price/price_amount, or your_price).
    if usd_equiv is not None:
        if raw.get("price_rub") is not None:
            secondary_amount = _quantize_4(raw["price_rub"], max_value=MAX_PRICE_AMOUNT)
            secondary_currency = "RUB"
        elif raw.get("price_vnd") is not None:
            secondary_amount = _quantize_4(raw["price_vnd"], max_value=MAX_PRICE_AMOUNT)
            secondary_currency = "VND"
        elif raw.get("your_price") is not None or raw.get("shop_price") is not None:
            local_val = (
                raw["your_price"] if raw.get("your_price") is not None else raw["shop_price"]
            )
            local_cur = (
                item_cur
                if item_cur and item_cur not in USD_EQUIVALENT_CURRENCIES
                else _non_usd_currency_from_map(raw.get("currency"))
            )
            if local_cur:
                secondary_amount = _quantize_4(local_val, max_value=MAX_PRICE_AMOUNT)
                secondary_currency = local_cur
        elif raw.get("price") is not None or raw.get("price_amount") is not None:
            local_raw = raw["price"] if raw.get("price") is not None else raw["price_amount"]
            if isinstance(local_raw, dict):
                local_cur = clean_currency(local_raw.get("currency") or item_cur or fallback_cur)
                if local_cur not in USD_EQUIVALENT_CURRENCIES:
                    secondary_amount = _quantize_4(
                        local_raw.get("amount"), max_value=MAX_PRICE_AMOUNT
                    )
                    secondary_currency = local_cur
            else:
                local_cur = (
                    item_cur
                    if item_cur and item_cur not in USD_EQUIVALENT_CURRENCIES
                    else (
                        _non_usd_currency_from_map(raw.get("currency"))
                        or (fallback_cur if fallback_cur not in USD_EQUIVALENT_CURRENCIES else "")
                    )
                )
                if local_cur:
                    secondary_amount = _quantize_4(local_raw, max_value=MAX_PRICE_AMOUNT)
                    secondary_currency = local_cur
        return usd_equiv, raw_usdt_cur, usd_equiv, secondary_amount, secondary_currency

    # 5. Standard major-unit price fields.
    raw_price: Any = None
    for key in (
        "reseller_cost",
        "your_price",
        "shop_price",
        "price",
        "price_amount",
        "public_price",
    ):
        if raw.get(key) is not None:
            raw_price = raw[key]
            break
    if raw_price is not None:
        if isinstance(raw_price, dict):
            cur = clean_currency(raw_price.get("currency") or item_cur or fallback_cur)
            cap = MAX_PRICE_USD if cur in USD_EQUIVALENT_CURRENCIES else MAX_PRICE_AMOUNT
            price_amount = _quantize_4(raw_price.get("amount"), max_value=cap)
        else:
            cur = item_cur or fallback_cur
            cap = MAX_PRICE_USD if cur in USD_EQUIVALENT_CURRENCIES else MAX_PRICE_AMOUNT
            price_amount = _quantize_4(raw_price, max_value=cap)
        if cur in USD_EQUIVALENT_CURRENCIES:
            usd_equiv = price_amount
            if raw.get("price_kopeks") is not None:
                kopeks = opt_nonneg_int(raw["price_kopeks"], max_value=10**12)
                if kopeks is not None:
                    secondary_amount = _quantize_4(
                        Decimal(kopeks) / Decimal("100"), max_value=MAX_PRICE_AMOUNT
                    )
                    secondary_currency = (
                        clean_currency(raw["settlement_currency"])
                        if isinstance(raw.get("settlement_currency"), str)
                        and raw["settlement_currency"].strip()
                        else "RUB"
                    )
        elif usd_equiv is None and exchange_rate is not None:
            usd_equiv = _convert_usd_via_exchange_rate(Decimal(price_amount), cur, exchange_rate)
        return price_amount, cur, usd_equiv, secondary_amount, secondary_currency

    # 6. Kopeks-only fallback (with optional envelope exchange_rate conversion).
    if raw.get("price_kopeks") is not None:
        kopeks = opt_nonneg_int(raw["price_kopeks"], max_value=10**12)
        if kopeks is None:
            raise SupplierAdapterError("invalid_payload")
        settlement_cur = (
            clean_currency(raw["settlement_currency"])
            if isinstance(raw.get("settlement_currency"), str)
            and raw["settlement_currency"].strip()
            else ""
        )
        cur = settlement_cur or item_cur or "RUB"
        major = Decimal(kopeks) / Decimal("100")
        price_amount = _quantize_4(major, max_value=MAX_PRICE_AMOUNT)
        usd_equiv = (
            price_amount
            if cur in USD_EQUIVALENT_CURRENCIES
            else _convert_usd_via_exchange_rate(major, cur, exchange_rate)
        )
        return price_amount, cur, usd_equiv, None, ""

    raise SupplierAdapterError("invalid_payload")


def _resolve_stock(raw: dict[str, Any]) -> tuple[str, int | None]:
    # Explicit unavailability flags always take precedence over numeric stock or unlimited flags.
    for flag_key in ("available", "in_stock", "is_in_stock"):
        if raw.get(flag_key) is False:
            return "out_of_stock", 0
    if raw.get("maintenance") is True:
        return "out_of_stock", 0

    unlimited = (
        raw.get("infinite_stock") is True
        or raw.get("unlimited") is True
        or raw.get("is_unlimited") is True
        or raw.get("stock_unlimited") is True
        or raw.get("is_manual") is True
    )
    if unlimited:
        return "manual", None

    # Check explicit integer stock counters first (ignoring booleans like available=false).
    for key in (
        "available_stock",
        "stock_count",
        "available_quantity",
        "stock",
        "available",
        "in_stock",
    ):
        if key not in raw:
            continue
        val = raw[key]
        if val is None:
            if key in ("stock", "available", "available_stock", "available_quantity"):
                return "manual", None
            continue
        if isinstance(val, bool):
            continue
        if isinstance(val, int):
            if val == -1 and key in ("stock", "available", "available_stock"):
                return "manual", None
            avail_int = opt_nonneg_int(val, max_value=MAX_SOLD_OR_STOCK)
            if avail_int is None:
                return "unknown", None
            if avail_int == 0:
                return "out_of_stock", 0
            return "in_stock", avail_int

    # Fall back to boolean availability flags.
    for key in ("available", "in_stock", "is_in_stock"):
        if key in raw and isinstance(raw[key], bool):
            if raw[key]:
                return "in_stock", None
            return "out_of_stock", 0
    return "unknown", None


def _resolve_warranty(
    raw: dict[str, Any], terms: dict[str, Any]
) -> tuple[int | None, int | None, str, str]:
    days: int | None = None
    minutes: int | None = None
    w_type = ""
    w_text = ""

    if raw.get("warranty_days") is not None:
        w_d = opt_nonneg_int(raw["warranty_days"], max_value=36_500)
        if w_d and w_d > 0:
            days = w_d
    if raw.get("warranty_hours") is not None:
        w_h = opt_nonneg_int(raw["warranty_hours"], max_value=36_500 * 24)
        if w_h and w_h > 0:
            minutes = w_h * 60
            if w_h % 24 == 0 and days is None:
                days = w_h // 24

    for candidate in (raw.get("warranty"), terms.get("warranty")):
        if isinstance(candidate, dict):
            if candidate.get("minutes") is not None:
                w_min = opt_nonneg_int(candidate["minutes"], max_value=36_500 * 24 * 60)
                if w_min is not None:
                    minutes = w_min
            if candidate.get("days") is not None:
                w_d = opt_nonneg_int(candidate["days"], max_value=36_500)
                if w_d and w_d > 0:
                    days = w_d
            if candidate.get("mode") == "duration" and candidate.get("value") is not None:
                unit = str(candidate.get("unit") or "").strip().lower()
                val = opt_nonneg_int(candidate["value"], max_value=36_500)
                if val and val > 0:
                    if unit in ("day", "days"):
                        days = val
                    elif unit in ("month", "months"):
                        days = min(36_500, val * 30)
                    elif unit in ("year", "years"):
                        days = min(36_500, val * 365)
                    elif unit in ("hour", "hours"):
                        minutes = val * 60
                        if val % 24 == 0 and days is None:
                            days = val // 24
            if isinstance(candidate.get("type"), str) and candidate["type"].strip():
                w_type = validate_safe_text(candidate["type"].strip())[:32].lower()
            for tk in ("text", "label"):
                if isinstance(candidate.get(tk), str) and candidate[tk].strip():
                    w_text = clean_markup_text(candidate[tk], single_line=True)[:300]
                    break
        elif isinstance(candidate, str) and candidate.strip() and not w_text:
            w_text = clean_markup_text(candidate, single_line=True)[:300]

    return days, minutes, w_type, w_text


def parse_structured_item(
    raw: Any,
    *,
    source_index: int,
    default_currency: str,
    parent_category: str = "",
    parent_name: str = "",
    exchange_rate: tuple[str, str, Decimal] | None = None,
) -> NormalizedSupplierItem:
    if not isinstance(raw, dict):
        raise SupplierAdapterError("invalid_payload")
    product_id = _extract_id(raw)
    name = _extract_name(raw, parent_name=parent_name)
    description = _extract_description(raw)
    raw_terms = raw.get("terms")
    terms: dict[str, Any] = raw_terms if isinstance(raw_terms, dict) else {}

    raw_type = (
        raw.get("product_type")
        or raw.get("delivery_type")
        or raw.get("delivery")
        or raw.get("stock_type")
        or raw.get("type")
        or "account"
    )
    if isinstance(raw_type, str) and raw_type.strip() and len(raw_type.strip()) <= 64:
        cleaned_type = validate_safe_text(raw_type.strip())
        product_type = _PRODUCT_TYPE_MAP.get(cleaned_type.lower(), cleaned_type)
    else:
        product_type = "account"

    raw_access = raw.get("access_type") or terms.get("access_type") or ""
    access_type = (
        clean_markup_text(raw_access, single_line=True)[:64]
        if isinstance(raw_access, str) and raw_access.strip()
        else ""
    )

    raw_region = raw.get("region") or terms.get("region") or ""
    region = (
        clean_markup_text(raw_region, single_line=True)[:64]
        if isinstance(raw_region, str) and raw_region.strip()
        else ""
    )

    upstream_category = _extract_category(raw, parent_category=parent_category)
    (
        price_amount,
        price_currency,
        usd_equiv,
        secondary_amount,
        secondary_currency,
    ) = _resolve_prices(raw, default_currency=default_currency, exchange_rate=exchange_rate)
    stock_status, available = _resolve_stock(raw)
    sold = opt_nonneg_int(raw.get("sold", 0)) or 0

    duration_days = opt_nonneg_int(
        (
            raw.get("duration_days")
            if raw.get("duration_days") is not None
            else terms.get("duration_days")
        ),
        max_value=36_500,
    )
    raw_dur_label = raw.get("duration") or terms.get("duration_text") or ""
    duration_label = (
        clean_markup_text(raw_dur_label, single_line=True)[:48]
        if isinstance(raw_dur_label, str) and raw_dur_label.strip()
        else duration_label_from_fields(duration_days, {})
    )

    raw_min = next(
        (
            raw[k]
            for k in ("min_quantity", "min_buy_qty", "min_qty", "minimumOrderQuantity")
            if raw.get(k) is not None
        ),
        1,
    )
    min_qty = opt_nonneg_int(raw_min, max_value=10_000)
    if min_qty is None or min_qty < 1:
        raise SupplierAdapterError("invalid_payload")

    raw_max = next(
        (
            raw[k]
            for k in ("max_quantity", "max_qty", "max_order_quantity")
            if raw.get(k) is not None
        ),
        None,
    )
    max_qty = opt_nonneg_int(raw_max, max_value=MAX_SOLD_OR_STOCK)
    if max_qty == 0:
        max_qty = None

    w_days, w_minutes, w_type, w_text = _resolve_warranty(raw, terms)

    return NormalizedSupplierItem(
        product_id=product_id,
        source_index=source_index,
        name=name,
        description=description,
        product_type=product_type,
        access_type=access_type,
        price_amount=price_amount,
        price_currency=price_currency,
        usd_equivalent_price=usd_equiv,
        secondary_price_amount=secondary_amount,
        secondary_price_currency=secondary_currency,
        stock_status=stock_status,
        available=available,
        sold=sold,
        duration_days=duration_days,
        duration_label=duration_label,
        min_quantity=min_qty,
        max_quantity=max_qty,
        region=region,
        upstream_category=upstream_category,
        structured_warranty_days=w_days,
        structured_warranty_minutes=w_minutes,
        structured_warranty_type=w_type,
        structured_warranty_text=w_text,
    )


_STANDALONE_PRICE_KEYS: tuple[str, ...] = (
    "your_price_usdt",
    "shop_price_usdt",
    "price_usdt",
    "price_usd",
    "unit_price_minor",
    "reseller_cost",
    "your_price",
    "shop_price",
    "price",
    "price_amount",
    "public_price",
    "price_kopeks",
)


def _has_own_price_field(raw: dict[str, Any]) -> bool:
    raw_prices = raw.get("prices")
    if isinstance(raw_prices, dict) and any(
        val is not None and not isinstance(val, bool) for val in raw_prices.values()
    ):
        return True
    return any(raw.get(key) is not None for key in _STANDALONE_PRICE_KEYS)


def expand_raw_entry(
    raw: Any,
    *,
    start_index: int,
    default_currency: str,
    parent_category: str = "",
    exchange_rate: tuple[str, str, Decimal] | None = None,
) -> list[NormalizedSupplierItem]:
    """Normalize one entry, expanding nested `variants` or `plans` lists when present."""
    if not isinstance(raw, dict):
        raise SupplierAdapterError("invalid_payload")
    if is_synthetic_test_item(raw):
        return []
    saw_empty_child_list = False
    for child_key in ("variants", "plans"):
        if child_key in raw and raw[child_key] is not None:
            children = raw[child_key]
            if not isinstance(children, list):
                raise SupplierAdapterError("invalid_payload")
            reject_incomplete_child_list(raw, len(children))
            if not children:
                saw_empty_child_list = True
                continue
            parent_title = ""
            for tk in ("name_en", "name", "title"):
                if isinstance(raw.get(tk), str) and raw[tk].strip():
                    parent_title = clean_markup_text(raw[tk], single_line=True)
                    break
            cat = _extract_category(raw, parent_category=parent_category) or parent_title
            out: list[NormalizedSupplierItem] = []
            for child in children:
                if is_synthetic_test_item(child):
                    continue
                out.append(
                    parse_structured_item(
                        child,
                        source_index=start_index + len(out),
                        default_currency=default_currency,
                        parent_category=cat,
                        parent_name=parent_title,
                        exchange_rate=exchange_rate,
                    )
                )
            return out
    if saw_empty_child_list and not _has_own_price_field(raw):
        return []
    return [
        parse_structured_item(
            raw,
            source_index=start_index,
            default_currency=default_currency,
            parent_category=parent_category,
            exchange_rate=exchange_rate,
        )
    ]


def parse_structured_balance(
    envelope: dict[str, Any], *, default_currency: str = "USD"
) -> WalletBalanceResult:
    """Normalize common single- and dual-currency wallet balance payloads."""
    node = envelope
    if isinstance(envelope.get("data"), dict) and not any(
        k in envelope
        for k in (
            "balance",
            "amount",
            "wallet_balance",
            "available_balance",
            "balance_minor",
            "balance_usdt",
            "balance_usd",
            "balance_vnd",
            "balance_rub",
        )
    ):
        node = envelope["data"]

    fallback_cur = clean_currency(default_currency or "USD")
    node_cur = (
        clean_currency(node["currency"])
        if isinstance(node.get("currency"), str) and node["currency"].strip()
        else (
            clean_currency(envelope["currency"])
            if isinstance(envelope.get("currency"), str) and envelope["currency"].strip()
            else ""
        )
    )

    # 1. Dual USD/USDT + VND or RUB wallets.
    usd_val = next(
        (
            node[k]
            for k in ("balance_usdt", "balance_usd", "usdt", "usd")
            if node.get(k) is not None
        ),
        None,
    )
    usd_cur = "USDT" if ("balance_usdt" in node or "usdt" in node) else "USD"
    vnd_val = next((node[k] for k in ("balance_vnd", "vnd") if node.get(k) is not None), None)
    rub_val = next((node[k] for k in ("balance_rub", "rub") if node.get(k) is not None), None)
    if usd_val is not None:
        amt = Decimal(canonical_decimal_str(usd_val, max_value=MAX_PRICE_AMOUNT, max_places=6))
        sec_amt: Decimal | None = None
        sec_cur = ""
        if vnd_val is not None:
            sec_amt = Decimal(
                canonical_decimal_str(vnd_val, max_value=MAX_PRICE_AMOUNT, max_places=6)
            )
            sec_cur = "VND"
        elif rub_val is not None:
            sec_amt = Decimal(
                canonical_decimal_str(rub_val, max_value=MAX_PRICE_AMOUNT, max_places=6)
            )
            sec_cur = "RUB"
        return WalletBalanceResult(
            amount=amt, currency=usd_cur, secondary_amount=sec_amt, secondary_currency=sec_cur
        )

    if vnd_val is not None:
        amt = Decimal(canonical_decimal_str(vnd_val, max_value=MAX_PRICE_AMOUNT, max_places=6))
        return WalletBalanceResult(amount=amt, currency="VND")
    if rub_val is not None:
        amt = Decimal(canonical_decimal_str(rub_val, max_value=MAX_PRICE_AMOUNT, max_places=6))
        return WalletBalanceResult(amount=amt, currency="RUB")

    # 2. Minor-unit wallet (`balance_minor`).
    if node.get("balance_minor") is not None:
        minor = node["balance_minor"]
        if isinstance(minor, bool) or not isinstance(minor, int):
            raise SupplierAdapterError("invalid_payload")
        if abs(minor) > 10**12:
            raise SupplierAdapterError("invalid_payload")
        amt = Decimal(minor) / Decimal("100")
        if amt < 0:
            amt = Decimal("0")
        return WalletBalanceResult(amount=amt, currency=node_cur or fallback_cur)

    # 3. Single major-unit balance key.
    raw_amount = next(
        (
            node[k]
            for k in ("available_balance", "wallet_balance", "balance", "amount")
            if node.get(k) is not None
        ),
        None,
    )
    if raw_amount is None:
        raise SupplierAdapterError("invalid_payload")
    amount_str = canonical_decimal_str(raw_amount, max_value=MAX_PRICE_AMOUNT, max_places=6)
    return WalletBalanceResult(amount=Decimal(amount_str), currency=node_cur or fallback_cur)


def fetch_structured_balance(
    conn: SupplierConnection,
    *,
    fetcher: FetchCallable,
    deadline: float,
    all_secrets: tuple[str, ...] = (),
) -> WalletBalanceResult | None:
    if not conn.balance_url:
        return None
    secrets = effective_secrets(conn, all_secrets)
    bal_query = (
        {"currency": conn.static_query_dict["currency"]}
        if "currency" in conn.static_query_dict
        else None
    )
    body = fetch_checked(
        conn,
        fetcher=fetcher,
        url=conn.balance_url,
        deadline=deadline,
        timeout_cap=BALANCE_FETCH_TIMEOUT_SECONDS,
        query_params=bal_query,
    )
    envelope = decode_json_strict(body)
    if not isinstance(envelope, dict):
        raise SupplierAdapterError("invalid_payload")
    assert_no_secret_echo(envelope, secrets)
    return parse_structured_balance(envelope, default_currency=conn.default_currency or "USD")
