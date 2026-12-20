"""Generic two-level parent-to-detail adapter for grouped catalog APIs.

Fetches the complete parent list using bounded offset pagination with explicit
count/total verification, validates every parent identifier as a safe single
path segment, fetches each parent's detail endpoint under a bounded worker pool
within the cumulative deadline, and expands all variants atomically. Any single
parent detail error fails the whole refresh closed.
"""

from __future__ import annotations

import concurrent.futures
import re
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
    decode_json_strict,
    effective_secrets,
    fetch_checked,
    opt_nonneg_int,
    validate_safe_text,
    verify_items_json_safe,
)
from apps.catalog.supplier_adapters.structured_items import (
    clean_markup_text,
    expand_raw_entry,
    fetch_structured_balance,
)

MAX_DETAIL_PARENTS = 100
DETAIL_FETCH_CONCURRENCY = 4
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _safe_parent_segment(raw: Any) -> str:
    if isinstance(raw, bool) or raw is None:
        raise SupplierAdapterError("invalid_payload")
    seg = str(raw) if isinstance(raw, int) else (raw.strip() if isinstance(raw, str) else "")
    if not seg or seg in (".", "..") or not _SAFE_SEGMENT_RE.fullmatch(seg):
        raise SupplierAdapterError("invalid_payload")
    return validate_safe_text(seg)


def _extract_parent_page(envelope: Any) -> tuple[list[Any], int | None, int | None]:
    if not isinstance(envelope, dict):
        raise SupplierAdapterError("invalid_payload")
    raw_list: list[Any] | None = None
    for key in ("data", "items", "products"):
        if key in envelope and isinstance(envelope[key], list):
            raw_list = envelope[key]
            break
    if raw_list is None:
        raise SupplierAdapterError("invalid_payload")
    raw_meta = envelope.get("meta")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else envelope
    total = None
    for tk in ("total", "count", "total_count", "totalCount"):
        if tk in meta and meta[tk] is not None:
            total = opt_nonneg_int(meta[tk], max_value=MAX_DETAIL_PARENTS * 10)
            break
    limit = opt_nonneg_int(meta.get("limit"), max_value=1000) if "limit" in meta else None
    return raw_list, total, limit


class ParentDetailV1Adapter:
    name = "parent_detail_v1"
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

        parents: list[tuple[str, str]] = []
        seen_parents: set[str] = set()
        expected_total: int | None = None
        total_bytes = 0
        pages_fetched = 0
        offset = 0

        while True:
            pages_fetched += 1
            if pages_fetched > MAX_PAGES:
                raise SupplierAdapterError("incomplete_feed")
            req_query: dict[str, str | int] = dict(base_query)
            if pages_fetched > 1 or "offset" in req_query:
                req_query["offset"] = offset
            body = fetch_checked(
                conn,
                fetcher=fetcher,
                url=conn.products_url,
                deadline=deadline,
                query_params=req_query or None,
            )
            total_bytes += len(body)
            if total_bytes > MAX_TOTAL_FEED_BYTES:
                raise SupplierAdapterError("invalid_payload")
            envelope = decode_json_strict(body)
            assert_no_secret_echo(envelope, secrets)

            page_rows, page_total, page_limit = _extract_parent_page(envelope)
            if page_total is not None:
                if expected_total is None:
                    expected_total = page_total
                elif page_total != expected_total:
                    raise SupplierAdapterError("incomplete_feed")
                if expected_total > MAX_DETAIL_PARENTS:
                    raise SupplierAdapterError("incomplete_feed")

            for row in page_rows:
                if not isinstance(row, dict):
                    raise SupplierAdapterError("invalid_payload")
                pid = _safe_parent_segment(row.get("id"))
                if pid in seen_parents:
                    raise SupplierAdapterError("incomplete_feed")
                seen_parents.add(pid)
                raw_title = row.get("title") or row.get("name") or ""
                title = (
                    clean_markup_text(raw_title, single_line=True)[:120]
                    if isinstance(raw_title, str) and raw_title.strip()
                    else ""
                )
                parents.append((pid, title))
                if len(parents) > MAX_DETAIL_PARENTS:
                    raise SupplierAdapterError("incomplete_feed")

            if expected_total is not None:
                if len(parents) > expected_total:
                    raise SupplierAdapterError("incomplete_feed")
                if len(parents) == expected_total:
                    break
                if not page_rows:
                    raise SupplierAdapterError("incomplete_feed")
                offset += len(page_rows)
                continue

            if page_limit is not None and page_limit > 0 and len(page_rows) < page_limit:
                break
            if not page_rows:
                raise SupplierAdapterError("incomplete_feed")
            offset += len(page_rows)

        if not parents:
            if catalog_mode == "in_stock_only":
                return AdapterCatalogResult(
                    items=[],
                    catalog_mode="in_stock_only",
                    is_complete=True,
                    currency=conn.default_currency or "USD",
                    source_lang="",
                    pages_fetched=pages_fetched,
                )
            raise SupplierAdapterError("empty_feed")

        base_url = conn.products_url.rstrip("/")

        def _fetch_one_detail(parent_entry: tuple[str, str]) -> tuple[str, str, bytes]:
            pid, ptitle = parent_entry
            detail_url = f"{base_url}/{pid}"
            detail_body = fetch_checked(
                conn,
                fetcher=fetcher,
                url=detail_url,
                deadline=deadline,
            )
            return pid, ptitle, detail_body

        detail_results: list[tuple[str, str, bytes]] = []
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(DETAIL_FETCH_CONCURRENCY, len(parents))
        ) as executor:
            futures = [executor.submit(_fetch_one_detail, entry) for entry in parents]
            for fut in futures:
                detail_results.append(fut.result())

        collected: list[NormalizedSupplierItem] = []
        seen_ids: set[str] = set()
        currencies: set[str] = set()
        default_currency = conn.default_currency or "USD"

        for _pid, ptitle, detail_body in detail_results:
            total_bytes += len(detail_body)
            if total_bytes > MAX_TOTAL_FEED_BYTES:
                raise SupplierAdapterError("invalid_payload")
            detail_env = decode_json_strict(detail_body)
            assert_no_secret_echo(detail_env, secrets)
            if not isinstance(detail_env, dict):
                raise SupplierAdapterError("invalid_payload")
            node = (
                detail_env.get("data") if isinstance(detail_env.get("data"), dict) else detail_env
            )
            if not isinstance(node, dict):
                raise SupplierAdapterError("invalid_payload")
            variants = node.get("variants")
            if isinstance(variants, list) and not variants:
                continue
            expanded = expand_raw_entry(
                node,
                start_index=len(collected),
                default_currency=default_currency,
                parent_category=ptitle,
            )
            for item in expanded:
                if item.product_id in seen_ids:
                    raise SupplierAdapterError("incomplete_feed")
                seen_ids.add(item.product_id)
                currencies.add(item.price_currency)
                collected.append(item)
                if len(collected) > MAX_ITEMS_PER_SUPPLIER:
                    raise SupplierAdapterError("invalid_payload")

        if not collected:
            if catalog_mode == "in_stock_only":
                return AdapterCatalogResult(
                    items=[],
                    catalog_mode="in_stock_only",
                    is_complete=True,
                    currency=default_currency,
                    source_lang="",
                    pages_fetched=pages_fetched + len(parents),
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
            pages_fetched=pages_fetched + len(parents),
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
