"""Generic bounded-pagination adapter for structured multi-currency catalog feeds.

Proves whole-catalog completion across cursor or page pagination within a single
cumulative wall-clock deadline and rejects every contradictory completion signal.
Supports both `full` and `in_stock_only` catalog modes.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from apps.catalog.supplier_adapters.base import (
    BALANCE_FETCH_TIMEOUT_SECONDS,
    MAX_ITEMS_PER_SUPPLIER,
    MAX_PAGES,
    MAX_PRICE_AMOUNT,
    MAX_PRICE_USD,
    MAX_SOLD_OR_STOCK,
    MAX_TOTAL_FEED_BYTES,
    USD_EQUIVALENT_CURRENCIES,
    AdapterCatalogResult,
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
    validate_safe_text,
    verify_items_json_safe,
)


def _extract_list(envelope: dict[str, Any]) -> list[Any]:
    for key in ("items", "products", "data"):
        if key in envelope:
            raw = envelope[key]
            if not isinstance(raw, list):
                raise SupplierAdapterError("invalid_payload")
            return raw
    raise SupplierAdapterError("invalid_payload")


def _extract_opt_bool(envelope: dict[str, Any], *keys: str) -> bool | None:
    """Inspect every present boolean alias key and fail closed on any disagreement."""
    found: list[bool] = []
    for key in keys:
        if key in envelope and envelope[key] is not None:
            val = envelope[key]
            if not isinstance(val, bool):
                raise SupplierAdapterError("invalid_payload")
            found.append(val)
    if not found:
        return None
    if len(set(found)) > 1:
        raise SupplierAdapterError("incomplete_feed")
    return found[0]


def _extract_opt_cursor(envelope: dict[str, Any]) -> tuple[bool, bool, str]:
    """Inspect every cursor alias key, distinguishing absent, explicit null, and non-empty."""
    present: list[tuple[bool, str]] = []
    for key in ("next_cursor", "nextCursor"):
        if key in envelope:
            val = envelope[key]
            if val is None:
                present.append((True, ""))
                continue
            if not isinstance(val, str) or len(val) > 256:
                raise SupplierAdapterError("invalid_payload")
            present.append((False, validate_safe_text(val.strip())))
    if not present:
        return False, False, ""
    if len(set(present)) > 1:
        raise SupplierAdapterError("incomplete_feed")
    is_null, cursor = present[0]
    return True, is_null, cursor


def _extract_opt_int(envelope: dict[str, Any], *keys: str) -> int | None:
    """Inspect every present integer alias key and fail closed on any disagreement."""
    found: list[int] = []
    for key in keys:
        if key in envelope and envelope[key] is not None:
            parsed = opt_nonneg_int(envelope[key])
            if parsed is not None:
                found.append(parsed)
    if not found:
        return None
    if len(set(found)) > 1:
        raise SupplierAdapterError("incomplete_feed")
    return found[0]


def _parse_structured_item(
    raw: Any, *, source_index: int, default_currency: str
) -> NormalizedSupplierItem:
    if not isinstance(raw, dict):
        raise SupplierAdapterError("invalid_payload")
    raw_id = raw.get("id") or raw.get("product_id") or raw.get("sku")
    if not isinstance(raw_id, str) or not raw_id.strip() or len(raw_id.strip()) > 128:
        raise SupplierAdapterError("invalid_payload")
    product_id = validate_safe_text(raw_id.strip())

    raw_name = raw.get("name") or raw.get("title")
    if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name.strip()) > 500:
        raise SupplierAdapterError("invalid_payload")
    name = validate_safe_text(raw_name.strip())

    raw_desc = raw.get("description", "")
    if raw_desc is None:
        description = ""
    elif isinstance(raw_desc, str) and len(raw_desc) <= 20_000:
        description = validate_safe_text(raw_desc)
    else:
        raise SupplierAdapterError("invalid_payload")

    raw_type = raw.get("product_type") or raw.get("delivery_type") or raw.get("type") or "account"
    if not isinstance(raw_type, str) or not raw_type.strip() or len(raw_type.strip()) > 64:
        raise SupplierAdapterError("invalid_payload")
    product_type = validate_safe_text(raw_type.strip())

    raw_access = raw.get("access_type", "")
    access_type = (
        validate_safe_text(raw_access.strip())
        if isinstance(raw_access, str) and len(raw_access.strip()) <= 64
        else ""
    )

    raw_region = raw.get("region", "")
    region = (
        validate_safe_text(raw_region.strip())
        if isinstance(raw_region, str) and len(raw_region.strip()) <= 64
        else ""
    )

    raw_cat = raw.get("category") or raw.get("category_name") or ""
    upstream_category = (
        validate_safe_text(raw_cat.strip())
        if isinstance(raw_cat, str) and len(raw_cat.strip()) <= 120
        else ""
    )

    # Price resolution: supports explicit price_usdt/price_usd, unit_price_minor, or price + currency.
    usd_equiv: str | None = None
    secondary_amount: str | None = None
    secondary_currency = ""

    raw_usdt = raw.get("price_usdt") if raw.get("price_usdt") is not None else raw.get("price_usd")
    if raw_usdt is not None:
        usd_equiv = canonical_decimal_str(raw_usdt, max_value=MAX_PRICE_USD, max_places=4)

    if "unit_price_minor" in raw and raw["unit_price_minor"] is not None:
        cur = clean_currency(raw.get("currency") or default_currency or "USD")
        minor_int = opt_nonneg_int(raw["unit_price_minor"], max_value=10**12)
        if minor_int is None:
            raise SupplierAdapterError("invalid_payload")
        major = Decimal(minor_int) / Decimal("100")
        price_amount = canonical_decimal_str(
            major,
            max_value=MAX_PRICE_USD if cur in USD_EQUIVALENT_CURRENCIES else MAX_PRICE_AMOUNT,
            max_places=4,
        )
        price_currency = cur
        if cur in USD_EQUIVALENT_CURRENCIES and usd_equiv is None:
            usd_equiv = price_amount
    elif raw.get("price") is not None or raw.get("price_amount") is not None:
        raw_price = raw.get("price") if raw.get("price") is not None else raw.get("price_amount")
        if isinstance(raw_price, dict):
            cur = clean_currency(raw_price.get("currency") or default_currency or "USD")
            price_amount = canonical_decimal_str(
                raw_price.get("amount"),
                max_value=MAX_PRICE_USD if cur in USD_EQUIVALENT_CURRENCIES else MAX_PRICE_AMOUNT,
                max_places=4,
            )
        else:
            cur = clean_currency(raw.get("currency") or default_currency or "USD")
            price_amount = canonical_decimal_str(
                raw_price,
                max_value=MAX_PRICE_USD if cur in USD_EQUIVALENT_CURRENCIES else MAX_PRICE_AMOUNT,
                max_places=4,
            )
        price_currency = cur
        if cur in USD_EQUIVALENT_CURRENCIES:
            usd_equiv = price_amount
        elif usd_equiv is not None:
            secondary_amount = price_amount
            secondary_currency = cur
            price_amount = usd_equiv
            price_currency = "USDT"
    elif usd_equiv is not None:
        price_amount = usd_equiv
        price_currency = "USDT"
        if raw.get("price_rub") is not None:
            secondary_amount = canonical_decimal_str(
                raw["price_rub"], max_value=MAX_PRICE_AMOUNT, max_places=4
            )
            secondary_currency = "RUB"
    else:
        raise SupplierAdapterError("invalid_payload")

    # Stock resolution.
    available: int | None = None
    if "available" in raw or "available_quantity" in raw or "stock" in raw:
        raw_avail = (
            raw["available"]
            if "available" in raw
            else raw["available_quantity"] if "available_quantity" in raw else raw["stock"]
        )
        if raw_avail is None:
            stock_status = "manual"
        else:
            avail_int = opt_nonneg_int(raw_avail, max_value=MAX_SOLD_OR_STOCK)
            if avail_int is None:
                stock_status = "unknown"
            elif avail_int == 0:
                stock_status = "out_of_stock"
                available = 0
            else:
                stock_status = "in_stock"
                available = avail_int
    elif "in_stock" in raw:
        if not isinstance(raw["in_stock"], bool):
            raise SupplierAdapterError("invalid_payload")
        stock_status = "in_stock" if raw["in_stock"] else "out_of_stock"
        available = None if raw["in_stock"] else 0
    else:
        stock_status = "unknown"

    sold = opt_nonneg_int(raw.get("sold", 0)) or 0
    duration_days = opt_nonneg_int(raw.get("duration_days"), max_value=3650)
    min_qty = opt_nonneg_int(raw.get("min_quantity", 1), max_value=10_000) or 1
    if min_qty < 1:
        raise SupplierAdapterError("invalid_payload")
    max_qty = opt_nonneg_int(raw.get("max_quantity"), max_value=MAX_SOLD_OR_STOCK)

    structured_days: int | None = None
    structured_minutes: int | None = None
    structured_type = ""
    structured_text = ""
    if "warranty_days" in raw and raw["warranty_days"] is not None:
        w_days = opt_nonneg_int(raw["warranty_days"], max_value=3650)
        if w_days and w_days > 0:
            structured_days = w_days
    raw_warranty = raw.get("warranty")
    if isinstance(raw_warranty, dict):
        if raw_warranty.get("minutes") is not None:
            w_min = opt_nonneg_int(raw_warranty["minutes"], max_value=3650 * 24 * 60)
            if w_min is not None:
                structured_minutes = w_min
        if raw_warranty.get("days") is not None:
            w_d = opt_nonneg_int(raw_warranty["days"], max_value=3650)
            if w_d is not None and w_d > 0:
                structured_days = w_d
        if isinstance(raw_warranty.get("type"), str):
            structured_type = validate_safe_text(raw_warranty["type"].strip())[:32].lower()
        if isinstance(raw_warranty.get("text"), str):
            structured_text = validate_safe_text(raw_warranty["text"].strip())[:300]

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
        duration_label=duration_label_from_fields(duration_days, {}),
        min_quantity=min_qty,
        max_quantity=max_qty,
        region=region,
        upstream_category=upstream_category,
        structured_warranty_days=structured_days,
        structured_warranty_minutes=structured_minutes,
        structured_warranty_type=structured_type,
        structured_warranty_text=structured_text,
    )


class PaginatedCatalogV1Adapter:
    name = "paginated_catalog_v1"
    default_catalog_mode = "full"

    def fetch_catalog(
        self,
        conn: SupplierConnection,
        *,
        fetcher: FetchCallable,
        deadline: float,
        all_secrets: tuple[str, ...] = (),
    ) -> AdapterCatalogResult:
        if conn.catalog_mode not in {"full", "in_stock_only"}:
            raise SupplierAdapterError("invalid_config")
        catalog_mode = conn.catalog_mode
        secrets = effective_secrets(conn, all_secrets)
        collected: list[NormalizedSupplierItem] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        currencies: set[str] = set()
        total_bytes = 0
        expected_total: int | None = None
        expected_total_pages: int | None = None
        pages_fetched = 0
        used_cursor_pagination = False
        next_query: dict[str, str | int] | None = None

        while True:
            pages_fetched += 1
            if pages_fetched > MAX_PAGES:
                raise SupplierAdapterError("incomplete_feed")

            body = fetch_checked(
                conn,
                fetcher=fetcher,
                url=conn.products_url,
                deadline=deadline,
                query_params=next_query,
            )
            total_bytes += len(body)
            if total_bytes > MAX_TOTAL_FEED_BYTES:
                raise SupplierAdapterError("invalid_payload")

            envelope = decode_json_strict(body)
            if not isinstance(envelope, dict):
                raise SupplierAdapterError("invalid_payload")
            assert_no_secret_echo(envelope, secrets)

            page_items = _extract_list(envelope)
            default_currency = ""
            if isinstance(envelope.get("currency"), str) and envelope["currency"].strip():
                default_currency = clean_currency(envelope["currency"])

            has_more = _extract_opt_bool(envelope, "has_more", "hasMore")
            _cursor_present, cursor_explicit_null, next_cursor = _extract_opt_cursor(envelope)
            page_num = _extract_opt_int(envelope, "page", "current_page", "currentPage")
            next_page = _extract_opt_int(envelope, "next_page", "nextPage")
            total_pages = _extract_opt_int(envelope, "total_pages", "totalPages")
            total_count = _extract_opt_int(envelope, "total", "total_count", "totalCount")

            if total_count is not None:
                if expected_total is None:
                    expected_total = total_count
                elif total_count != expected_total:
                    raise SupplierAdapterError("incomplete_feed")
            if total_pages is not None:
                if expected_total_pages is None:
                    expected_total_pages = total_pages
                elif total_pages != expected_total_pages:
                    raise SupplierAdapterError("incomplete_feed")

            if expected_total_pages == 0:
                if (
                    pages_fetched != 1
                    or page_items
                    or next_cursor
                    or next_page is not None
                    or has_more is True
                    or (expected_total is not None and expected_total != 0)
                    or (page_num is not None and page_num not in (0, 1))
                ):
                    raise SupplierAdapterError("incomplete_feed")
            else:
                if page_num is not None and page_num != pages_fetched:
                    raise SupplierAdapterError("incomplete_feed")
                if expected_total_pages is not None and pages_fetched > expected_total_pages:
                    raise SupplierAdapterError("incomplete_feed")

            for raw_item in page_items:
                item = _parse_structured_item(
                    raw_item, source_index=len(collected), default_currency=default_currency
                )
                if item.product_id in seen_ids:
                    raise SupplierAdapterError("incomplete_feed")
                seen_ids.add(item.product_id)
                currencies.add(item.price_currency)
                collected.append(item)
                if len(collected) > MAX_ITEMS_PER_SUPPLIER:
                    raise SupplierAdapterError("invalid_payload")

            if expected_total is not None and len(collected) > expected_total:
                raise SupplierAdapterError("incomplete_feed")

            # Contradictory continuation checks across all pagination signals.
            at_last_page = (
                expected_total_pages is not None and pages_fetched >= expected_total_pages
            )
            at_expected_total = expected_total is not None and len(collected) == expected_total
            if next_page is not None and next_page != pages_fetched + 1:
                raise SupplierAdapterError("incomplete_feed")
            if has_more is True:
                if not page_items:
                    raise SupplierAdapterError("incomplete_feed")
                if not next_cursor and next_page is None and expected_total_pages is None:
                    raise SupplierAdapterError("incomplete_feed")
                if at_last_page or at_expected_total:
                    raise SupplierAdapterError("incomplete_feed")
            if has_more is False:
                if next_cursor or next_page is not None:
                    raise SupplierAdapterError("incomplete_feed")
                if expected_total_pages is not None and pages_fetched < expected_total_pages:
                    raise SupplierAdapterError("incomplete_feed")
            if next_cursor:
                if not page_items or at_last_page or at_expected_total:
                    raise SupplierAdapterError("incomplete_feed")
                assert_no_secret_echo(next_cursor, secrets)
            if cursor_explicit_null:
                if next_page is not None:
                    raise SupplierAdapterError("incomplete_feed")
                if expected_total_pages is not None and pages_fetched < expected_total_pages:
                    raise SupplierAdapterError("incomplete_feed")
                if expected_total is not None and len(collected) < expected_total:
                    raise SupplierAdapterError("incomplete_feed")
            if next_page is not None and (not page_items or at_last_page or at_expected_total):
                raise SupplierAdapterError("incomplete_feed")
            if (
                expected_total_pages is not None
                and pages_fetched < expected_total_pages
                and at_expected_total
            ):
                raise SupplierAdapterError("incomplete_feed")

            # Determine whether another page is required.
            if next_cursor:
                if next_cursor in seen_cursors:
                    raise SupplierAdapterError("incomplete_feed")
                seen_cursors.add(next_cursor)
                used_cursor_pagination = True
                next_query = {"cursor": next_cursor}
                continue
            if next_page is not None or (
                expected_total_pages is not None and pages_fetched < expected_total_pages
            ):
                if not page_items:
                    raise SupplierAdapterError("incomplete_feed")
                next_query = {"page": pages_fetched + 1}
                continue

            # Terminal page reached: require affirmative completion proof and exact consistency.
            has_terminal_proof = (
                has_more is False
                or (used_cursor_pagination and cursor_explicit_null)
                or (
                    expected_total_pages is not None
                    and (
                        pages_fetched == expected_total_pages
                        or (expected_total_pages == 0 and not collected)
                    )
                )
                or (expected_total is not None and len(collected) == expected_total)
            )
            if not has_terminal_proof:
                raise SupplierAdapterError("incomplete_feed")
            if expected_total is not None and len(collected) != expected_total:
                raise SupplierAdapterError("incomplete_feed")
            if (
                expected_total_pages is not None
                and expected_total_pages > 0
                and pages_fetched != expected_total_pages
            ):
                raise SupplierAdapterError("incomplete_feed")
            break

        if not collected:
            if catalog_mode == "in_stock_only":
                return AdapterCatalogResult(
                    items=[],
                    catalog_mode="in_stock_only",
                    is_complete=True,
                    currency=default_currency or "USD",
                    source_lang="",
                    pages_fetched=pages_fetched,
                )
            raise SupplierAdapterError("empty_feed")

        verify_items_json_safe(collected, secrets)
        summary_currency = next(iter(currencies)) if len(currencies) == 1 else "MIXED"
        return AdapterCatalogResult(
            items=collected,
            catalog_mode=catalog_mode,
            is_complete=True,
            currency=summary_currency,
            source_lang="",
            pages_fetched=pages_fetched,
        )

    def fetch_balance(
        self,
        conn: SupplierConnection,
        *,
        fetcher: FetchCallable,
        deadline: float,
        all_secrets: tuple[str, ...] = (),
    ) -> WalletBalanceResult | None:
        if not conn.balance_url:
            return None
        secrets = effective_secrets(conn, all_secrets)
        body = fetch_checked(
            conn,
            fetcher=fetcher,
            url=conn.balance_url,
            deadline=deadline,
            timeout_cap=BALANCE_FETCH_TIMEOUT_SECONDS,
        )
        envelope = decode_json_strict(body)
        if not isinstance(envelope, dict):
            raise SupplierAdapterError("invalid_payload")
        assert_no_secret_echo(envelope, secrets)
        raw_amount = envelope.get("balance") if "balance" in envelope else envelope.get("amount")
        amount_str = canonical_decimal_str(raw_amount, max_value=MAX_PRICE_AMOUNT, max_places=6)
        currency = clean_currency(envelope.get("currency") or "USD")
        return WalletBalanceResult(amount=Decimal(amount_str), currency=currency)
