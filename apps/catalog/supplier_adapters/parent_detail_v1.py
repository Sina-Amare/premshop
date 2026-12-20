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
from dataclasses import replace
from typing import Any

from apps.catalog.supplier_adapters.base import (
    MAX_ITEMS_PER_SUPPLIER,
    MAX_PAGES,
    MAX_RESPONSE_BYTES,
    MAX_TOTAL_FEED_BYTES,
    AdapterCatalogResult,
    FetchCallable,
    NormalizedSupplierItem,
    SupplierAdapterError,
    SupplierConnection,
    WalletBalanceResult,
    assert_no_secret_echo,
    collect_metadata_nodes,
    decode_json_strict,
    effective_secrets,
    extract_opt_bool,
    extract_opt_cursor,
    extract_opt_int,
    fetch_checked,
    reject_incomplete_child_list,
    reject_unexpected_pagination,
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


def _extract_parent_page(envelope: Any) -> tuple[list[Any], tuple[dict[str, Any], ...]]:
    if not isinstance(envelope, dict):
        raise SupplierAdapterError("invalid_payload")
    outer_nodes = collect_metadata_nodes(envelope)
    for key in ("data", "items", "products"):
        if key in envelope:
            raw = envelope[key]
            if isinstance(raw, list):
                return raw, outer_nodes
            if key == "data" and isinstance(raw, dict):
                inner_nodes = collect_metadata_nodes(raw)
                for inner_key in ("data", "items", "products"):
                    if inner_key in raw and isinstance(raw[inner_key], list):
                        return raw[inner_key], (*outer_nodes, *inner_nodes)
            raise SupplierAdapterError("invalid_payload")
    raise SupplierAdapterError("invalid_payload")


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
        expected_total_pages: int | None = None
        static_limit = _parse_static_limit(base_query)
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
            remaining_list_bytes = MAX_TOTAL_FEED_BYTES - total_bytes
            if remaining_list_bytes <= 0:
                raise SupplierAdapterError("invalid_payload")
            body = fetch_checked(
                conn,
                fetcher=fetcher,
                url=conn.products_url,
                deadline=deadline,
                query_params=req_query or None,
                max_bytes=min(MAX_RESPONSE_BYTES, remaining_list_bytes),
            )
            total_bytes += len(body)
            if total_bytes > MAX_TOTAL_FEED_BYTES:
                raise SupplierAdapterError("invalid_payload")
            envelope = decode_json_strict(body)
            assert_no_secret_echo(envelope, secrets)

            page_rows, meta_nodes = _extract_parent_page(envelope)
            has_more = extract_opt_bool(meta_nodes, "has_more", "hasMore", "has_next", "hasNext")
            _cursor_present, cursor_explicit_null, next_cursor = extract_opt_cursor(meta_nodes)
            if next_cursor:
                raise SupplierAdapterError("incomplete_feed")
            page_num = extract_opt_int(meta_nodes, "page", "current_page", "currentPage")
            next_page = extract_opt_int(meta_nodes, "next_page", "nextPage")
            total_pages = extract_opt_int(
                meta_nodes, "total_pages", "totalPages", "pages", "last_page", "lastPage"
            )
            page_total = extract_opt_int(
                meta_nodes,
                "total",
                "count",
                "total_count",
                "totalCount",
                "total_products",
                max_value=MAX_DETAIL_PARENTS * 10,
            )
            resp_offset = extract_opt_int(meta_nodes, "offset")
            page_limit = extract_opt_int(meta_nodes, "limit", max_value=1000)

            if page_total is not None:
                if expected_total is None:
                    expected_total = page_total
                elif page_total != expected_total:
                    raise SupplierAdapterError("incomplete_feed")
                if expected_total > MAX_DETAIL_PARENTS:
                    raise SupplierAdapterError("incomplete_feed")
            if total_pages is not None:
                if expected_total_pages is None:
                    expected_total_pages = total_pages
                elif total_pages != expected_total_pages:
                    raise SupplierAdapterError("incomplete_feed")

            if expected_total_pages == 0:
                if (
                    pages_fetched != 1
                    or page_rows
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

            if resp_offset is not None and resp_offset != len(parents):
                raise SupplierAdapterError("incomplete_feed")
            if page_limit is not None and len(page_rows) > page_limit:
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

            if expected_total is not None and len(parents) > expected_total:
                raise SupplierAdapterError("incomplete_feed")

            at_last_page = (
                expected_total_pages is not None and pages_fetched >= expected_total_pages
            )
            at_expected_total = expected_total is not None and len(parents) == expected_total
            effective_limit = page_limit or static_limit
            is_short_page = effective_limit is not None and len(page_rows) < effective_limit

            if next_page is not None and next_page != pages_fetched + 1:
                raise SupplierAdapterError("incomplete_feed")
            if has_more is True and (not page_rows or at_last_page or at_expected_total):
                raise SupplierAdapterError("incomplete_feed")
            if has_more is False:
                if next_page is not None:
                    raise SupplierAdapterError("incomplete_feed")
                if expected_total_pages is not None and pages_fetched < expected_total_pages:
                    raise SupplierAdapterError("incomplete_feed")
                if expected_total is not None and len(parents) < expected_total:
                    raise SupplierAdapterError("incomplete_feed")
            if cursor_explicit_null:
                if next_page is not None:
                    raise SupplierAdapterError("incomplete_feed")
                if expected_total_pages is not None and pages_fetched < expected_total_pages:
                    raise SupplierAdapterError("incomplete_feed")
                if expected_total is not None and len(parents) < expected_total:
                    raise SupplierAdapterError("incomplete_feed")
            if next_page is not None and (not page_rows or at_last_page or at_expected_total):
                raise SupplierAdapterError("incomplete_feed")
            if (
                expected_total_pages is not None
                and pages_fetched < expected_total_pages
                and at_expected_total
            ):
                raise SupplierAdapterError("incomplete_feed")

            # Continue offset pagination only while more parents are expected and rows arrived.
            needs_more = (
                (expected_total is not None and len(parents) < expected_total)
                or (expected_total_pages is not None and pages_fetched < expected_total_pages)
                or has_more is True
                or next_page is not None
                or (
                    expected_total is None
                    and expected_total_pages is None
                    and has_more is None
                    and effective_limit is not None
                    and len(page_rows) == effective_limit
                )
            )
            if needs_more:
                if not page_rows or (has_more is True and is_short_page and expected_total is None):
                    raise SupplierAdapterError("incomplete_feed")
                offset += len(page_rows)
                continue

            has_terminal_proof = (
                at_expected_total
                or has_more is False
                or (
                    expected_total_pages is not None
                    and (
                        pages_fetched == expected_total_pages
                        or (expected_total_pages == 0 and not parents)
                    )
                )
                or is_short_page
            )
            if not has_terminal_proof:
                raise SupplierAdapterError("incomplete_feed")
            break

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
        default_currency = conn.default_currency or "USD"

        def _fetch_one_detail(
            parent_index: int, pid: str, ptitle: str, req_max_bytes: int
        ) -> tuple[int, str, str, bytes]:
            detail_url = f"{base_url}/{pid}"
            detail_body = fetch_checked(
                conn,
                fetcher=fetcher,
                url=detail_url,
                deadline=deadline,
                max_bytes=req_max_bytes,
            )
            return parent_index, pid, ptitle, detail_body

        def _parse_detail_body(ptitle: str, detail_body: bytes) -> list[NormalizedSupplierItem]:
            detail_env = decode_json_strict(detail_body)
            assert_no_secret_echo(detail_env, secrets)
            if not isinstance(detail_env, dict):
                raise SupplierAdapterError("invalid_payload")
            node = (
                detail_env.get("data") if isinstance(detail_env.get("data"), dict) else detail_env
            )
            if not isinstance(node, dict):
                raise SupplierAdapterError("invalid_payload")
            expected_children = 1
            for child_key in ("variants", "plans"):
                if child_key in node and node[child_key] is not None:
                    if not isinstance(node[child_key], list):
                        raise SupplierAdapterError("invalid_payload")
                    expected_children = len(node[child_key])
                    break
            reject_unexpected_pagination(detail_env, expected_children)
            reject_incomplete_child_list(detail_env, expected_children)
            if node is not detail_env:
                reject_unexpected_pagination(node, expected_children)
                reject_incomplete_child_list(node, expected_children)
            return expand_raw_entry(
                node,
                start_index=0,
                default_currency=default_currency,
                parent_category=ptitle,
            )

        max_workers = max(1, min(DETAIL_FETCH_CONCURRENCY, len(parents)))
        per_parent_items: list[list[NormalizedSupplierItem]] = [[] for _ in parents]
        running_item_count = 0
        pending_parents: list[tuple[int, str, str]] = [
            (idx, pid, ptitle) for idx, (pid, ptitle) in enumerate(parents)
        ]
        next_parent_pos = 0
        in_flight: dict[concurrent.futures.Future[tuple[int, str, str, bytes]], int] = {}
        reserved_bytes = 0

        def _schedule_up_to_cap(executor: concurrent.futures.ThreadPoolExecutor) -> None:
            nonlocal next_parent_pos, reserved_bytes
            while len(in_flight) < max_workers and next_parent_pos < len(pending_parents):
                unreserved = MAX_TOTAL_FEED_BYTES - total_bytes - reserved_bytes
                if unreserved <= 0:
                    if in_flight:
                        return
                    raise SupplierAdapterError("invalid_payload")
                # Reserve a full response cap for parallel reads; near the aggregate limit, wait
                # for in-flight reads to finish and fall back to sequential bounded reads.
                if unreserved >= MAX_RESPONSE_BYTES:
                    req_max_bytes = MAX_RESPONSE_BYTES
                elif in_flight:
                    return
                else:
                    req_max_bytes = unreserved
                p_idx, pid, ptitle = pending_parents[next_parent_pos]
                next_parent_pos += 1
                reserved_bytes += req_max_bytes
                fut = executor.submit(_fetch_one_detail, p_idx, pid, ptitle, req_max_bytes)
                in_flight[fut] = req_max_bytes

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
        try:
            _schedule_up_to_cap(executor)
            while in_flight:
                done, _ = concurrent.futures.wait(
                    in_flight.keys(), return_when=concurrent.futures.FIRST_COMPLETED
                )
                for fut in done:
                    reserved = in_flight.pop(fut)
                    reserved_bytes -= reserved
                    p_idx, _pid, ptitle, detail_body = fut.result()
                    if len(detail_body) > reserved:
                        raise SupplierAdapterError("invalid_payload")
                    total_bytes += len(detail_body)
                    if total_bytes > MAX_TOTAL_FEED_BYTES:
                        raise SupplierAdapterError("invalid_payload")
                    expanded = _parse_detail_body(ptitle, detail_body)
                    del detail_body
                    running_item_count += len(expanded)
                    if running_item_count > MAX_ITEMS_PER_SUPPLIER:
                        raise SupplierAdapterError("invalid_payload")
                    per_parent_items[p_idx] = expanded
                _schedule_up_to_cap(executor)
        finally:
            executor.shutdown(wait=True, cancel_futures=True)

        collected: list[NormalizedSupplierItem] = []
        seen_ids: set[str] = set()
        currencies: set[str] = set()
        for group_items in per_parent_items:
            for item in group_items:
                if item.product_id in seen_ids:
                    raise SupplierAdapterError("incomplete_feed")
                seen_ids.add(item.product_id)
                currencies.add(item.price_currency)
                collected.append(replace(item, source_index=len(collected)))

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
