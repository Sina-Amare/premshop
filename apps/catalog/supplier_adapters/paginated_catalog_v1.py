"""Generic bounded-pagination adapter for structured multi-currency catalog feeds.

Proves whole-catalog completion across cursor, page, or offset pagination within
a single cumulative wall-clock deadline and rejects every contradictory
completion signal. Supports both `full` and `in_stock_only` catalog modes.
"""

from __future__ import annotations

from typing import Any

from apps.catalog.supplier_adapters.base import (
    MAX_ITEMS_PER_SUPPLIER,
    MAX_PAGES,
    MAX_TOTAL_FEED_BYTES,
    AdapterCatalogResult,
    FetchCallable,
    NormalizedSupplierItem,
    SupplierAdapterError,
    SupplierConnection,
    WalletBalanceResult,
    assert_no_secret_echo,
    clean_currency,
    decode_json_strict,
    effective_secrets,
    fetch_checked,
    opt_nonneg_int,
    validate_safe_text,
    verify_items_json_safe,
)
from apps.catalog.supplier_adapters.structured_items import (
    expand_raw_entry,
    fetch_structured_balance,
)


def _extract_page_container(payload: Any) -> tuple[list[Any], dict[str, Any], dict[str, Any], bool]:
    """Return (page_items, primary_meta_node, secondary_meta_node, is_bare_list)."""
    if isinstance(payload, list):
        return payload, {}, {}, True
    if not isinstance(payload, dict):
        raise SupplierAdapterError("invalid_payload")
    raw_meta = payload.get("meta")
    meta_node: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    raw_pag = payload.get("pagination")
    pag_node: dict[str, Any] = raw_pag if isinstance(raw_pag, dict) else {}
    secondary: dict[str, Any] = {**pag_node, **meta_node}
    for key in ("items", "products", "data"):
        if key in payload:
            raw = payload[key]
            if isinstance(raw, list):
                return raw, payload, secondary, False
            if key == "data" and isinstance(raw, dict):
                raw_inner_meta = raw.get("meta")
                inner_meta: dict[str, Any] = (
                    raw_inner_meta if isinstance(raw_inner_meta, dict) else {}
                )
                raw_inner_pag = raw.get("pagination")
                inner_pag: dict[str, Any] = raw_inner_pag if isinstance(raw_inner_pag, dict) else {}
                for inner_key in ("items", "products", "data"):
                    if inner_key in raw:
                        inner_raw = raw[inner_key]
                        if not isinstance(inner_raw, list):
                            raise SupplierAdapterError("invalid_payload")
                        merged_sec: dict[str, Any] = {**secondary, **inner_pag, **inner_meta}
                        return inner_raw, raw, merged_sec, False
            raise SupplierAdapterError("invalid_payload")
    raise SupplierAdapterError("invalid_payload")


def _extract_opt_bool(
    primary: dict[str, Any], secondary: dict[str, Any], *keys: str
) -> bool | None:
    """Inspect every present boolean alias key and fail closed on any disagreement."""
    found: list[bool] = []
    for node in (primary, secondary):
        for key in keys:
            if key in node and node[key] is not None:
                val = node[key]
                if not isinstance(val, bool):
                    raise SupplierAdapterError("invalid_payload")
                found.append(val)
    if not found:
        return None
    if len(set(found)) > 1:
        raise SupplierAdapterError("incomplete_feed")
    return found[0]


def _extract_opt_cursor(
    primary: dict[str, Any], secondary: dict[str, Any]
) -> tuple[bool, bool, str]:
    """Inspect every cursor alias key, distinguishing absent, explicit null, and non-empty."""
    present: list[tuple[bool, str]] = []
    for node in (primary, secondary):
        for key in ("next_cursor", "nextCursor"):
            if key in node:
                val = node[key]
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


def _extract_opt_int(primary: dict[str, Any], secondary: dict[str, Any], *keys: str) -> int | None:
    """Inspect every present integer alias key and fail closed on any disagreement."""
    found: list[int] = []
    for node in (primary, secondary):
        for key in keys:
            if key in node and node[key] is not None:
                parsed = opt_nonneg_int(node[key])
                if parsed is not None:
                    found.append(parsed)
    if not found:
        return None
    if len(set(found)) > 1:
        raise SupplierAdapterError("incomplete_feed")
    return found[0]


def _parse_static_limit(base_query: dict[str, str | int]) -> int | None:
    raw = base_query.get("limit")
    if raw is None:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw > 0 else None
    if isinstance(raw, str) and raw.isdigit():
        val = int(raw)
        return val if val > 0 else None
    return None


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
        base_query = conn.static_query_dict
        static_limit = _parse_static_limit(base_query)

        collected: list[NormalizedSupplierItem] = []
        raw_entries_seen = 0
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        currencies: set[str] = set()
        total_bytes = 0
        expected_total: int | None = None
        expected_total_pages: int | None = None
        pages_fetched = 0
        used_cursor_pagination = False
        next_page_query: dict[str, str | int] | None = None

        while True:
            pages_fetched += 1
            if pages_fetched > MAX_PAGES:
                raise SupplierAdapterError("incomplete_feed")

            req_query: dict[str, str | int] | None
            if base_query or next_page_query:
                req_query = {**base_query, **(next_page_query or {})}
            else:
                req_query = None

            body = fetch_checked(
                conn,
                fetcher=fetcher,
                url=conn.products_url,
                deadline=deadline,
                query_params=req_query,
            )
            total_bytes += len(body)
            if total_bytes > MAX_TOTAL_FEED_BYTES:
                raise SupplierAdapterError("invalid_payload")

            payload = decode_json_strict(body)
            assert_no_secret_echo(payload, secrets)

            page_items, primary, secondary, is_bare_list = _extract_page_container(payload)

            default_currency = conn.default_currency or ""
            for cur_src in (primary, payload if isinstance(payload, dict) else {}):
                if isinstance(cur_src.get("currency"), str) and cur_src["currency"].strip():
                    default_currency = clean_currency(cur_src["currency"])
                    break

            has_more = _extract_opt_bool(primary, secondary, "has_more", "hasMore")
            _cursor_present, cursor_explicit_null, next_cursor = _extract_opt_cursor(
                primary, secondary
            )
            page_num = _extract_opt_int(primary, secondary, "page", "current_page", "currentPage")
            next_page = _extract_opt_int(primary, secondary, "next_page", "nextPage")
            total_pages = _extract_opt_int(
                primary, secondary, "total_pages", "totalPages", "pages", "last_page", "lastPage"
            )
            total_count = _extract_opt_int(
                primary,
                secondary,
                "total",
                "total_count",
                "totalCount",
                "total_products",
            )
            resp_offset = _extract_opt_int(primary, secondary, "offset")
            resp_limit = _extract_opt_int(primary, secondary, "limit")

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

            if resp_offset is not None and resp_offset != raw_entries_seen:
                raise SupplierAdapterError("incomplete_feed")

            raw_entries_seen += len(page_items)
            for raw_item in page_items:
                expanded = expand_raw_entry(
                    raw_item,
                    start_index=len(collected),
                    default_currency=default_currency or "USD",
                )
                for item in expanded:
                    if item.product_id in seen_ids:
                        raise SupplierAdapterError("incomplete_feed")
                    seen_ids.add(item.product_id)
                    currencies.add(item.price_currency)
                    collected.append(item)
                    if len(collected) > MAX_ITEMS_PER_SUPPLIER:
                        raise SupplierAdapterError("invalid_payload")

            if expected_total is not None and raw_entries_seen > expected_total:
                raise SupplierAdapterError("incomplete_feed")

            # Contradictory continuation checks across all pagination signals.
            at_last_page = (
                expected_total_pages is not None and pages_fetched >= expected_total_pages
            )
            at_expected_total = expected_total is not None and raw_entries_seen == expected_total
            if next_page is not None and next_page != pages_fetched + 1:
                raise SupplierAdapterError("incomplete_feed")
            if has_more is True:
                if not page_items:
                    raise SupplierAdapterError("incomplete_feed")
                if (
                    not next_cursor
                    and next_page is None
                    and expected_total_pages is None
                    and resp_offset is None
                ):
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
                if expected_total is not None and raw_entries_seen < expected_total:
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
                next_page_query = {"cursor": next_cursor}
                continue

            if next_page is not None or (
                expected_total_pages is not None and pages_fetched < expected_total_pages
            ):
                if not page_items:
                    raise SupplierAdapterError("incomplete_feed")
                next_page_query = {"page": pages_fetched + 1}
                continue

            # Offset + limit pagination with explicit `total`.
            effective_limit = resp_limit or static_limit
            if (
                resp_offset is not None
                and expected_total is not None
                and raw_entries_seen < expected_total
            ):
                if not page_items:
                    raise SupplierAdapterError("incomplete_feed")
                next_page_query = {"offset": raw_entries_seen}
                if effective_limit is not None:
                    next_page_query["limit"] = effective_limit
                continue

            # Explicit short-page offset pagination (bare lists or envelopes configured with static `limit`
            # and no cursor/page/total pagination metadata).
            has_explicit_envelope_paging = (
                any(
                    x is not None
                    for x in (has_more, page_num, next_page, total_pages, total_count, resp_offset)
                )
                or _cursor_present
            )
            if (
                static_limit is not None
                and not has_explicit_envelope_paging
                and (is_bare_list or isinstance(payload, dict))
            ):
                if len(page_items) > static_limit:
                    raise SupplierAdapterError("incomplete_feed")
                if len(page_items) == static_limit:
                    next_page_query = {"limit": static_limit, "offset": raw_entries_seen}
                    continue
                # Short page (`len(page_items) < static_limit`) proves terminal page.
                break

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
                or (expected_total is not None and raw_entries_seen == expected_total)
            )
            if not has_terminal_proof:
                raise SupplierAdapterError("incomplete_feed")
            if expected_total is not None and raw_entries_seen != expected_total:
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
        return fetch_structured_balance(
            conn, fetcher=fetcher, deadline=deadline, all_secrets=all_secrets
        )
