"""Generic single-response read-only catalog adapter for unpaginated JSON feeds.

Accepts bare JSON arrays or single-response envelopes (`services`, `products`,
`items`, `data`) while failing closed if any pagination continuation signal or
count mismatch appears. Supports both `full` and `in_stock_only` catalog modes.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl, urlsplit

from apps.catalog.supplier_adapters.base import (
    AdapterCatalogResult,
    CatalogItems,
    FetchCallable,
    SupplierAdapterError,
    SupplierConnection,
    WalletBalanceResult,
    assert_no_secret_echo,
    collect_metadata_nodes,
    decode_json_strict,
    effective_secrets,
    entry_list,
    extract_opt_currency,
    fetch_checked,
    no_list,
    reject_unexpected_pagination,
)
from apps.catalog.supplier_adapters.structured_items import (
    expand_raw_entry,
    extract_exchange_rate,
    fetch_structured_balance,
)


def _extract_flat_list(payload: Any) -> tuple[list[Any], dict[str, Any] | None]:
    if isinstance(payload, list):
        return payload, None
    if not isinstance(payload, dict):
        raise no_list()
    # Prefer flat offer lists (`services`) over grouped lists when both appear.
    keys = ("services", "products", "items", "data")
    for key in keys:
        raw = payload.get(key)
        if (entries := entry_list(raw)) is not None:
            return entries, payload
        if key == "data" and isinstance(raw, dict):
            for inner_key in keys:
                if (entries := entry_list(raw.get(inner_key))) is not None:
                    return entries, raw
    raise no_list()


def _reject_noninitial_static_pagination(conn: SupplierConnection) -> None:
    """Fail closed if a single-shot flat feed is configured with a non-initial page/offset/cursor."""
    params = [
        *parse_qsl(urlsplit(conn.products_url).query, keep_blank_values=True),
        *conn.static_query,
    ]
    for raw_key, raw_val in params:
        key = raw_key.strip().lower()
        val = str(raw_val).strip()
        if key in {"offset", "skip"}:
            if val != "0":
                raise SupplierAdapterError("invalid_config")
        elif key in {"page", "current_page", "currentpage"}:
            if val != "1":
                raise SupplierAdapterError("invalid_config")
        elif key in {
            "cursor",
            "next_cursor",
            "nextcursor",
            "after",
            "page_token",
            "pagetoken",
            "next_page",
            "nextpage",
        }:
            if val:
                raise SupplierAdapterError("invalid_config")


class FlatCatalogV1Adapter:
    name = "flat_catalog_v1"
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
        _reject_noninitial_static_pagination(conn)
        secrets = effective_secrets(conn, all_secrets)

        query_params = conn.static_query_dict or None
        body = fetch_checked(
            conn,
            fetcher=fetcher,
            url=conn.products_url,
            deadline=deadline,
            query_params=query_params,
        )
        payload = decode_json_strict(body)
        assert_no_secret_echo(payload, secrets)

        raw_items, envelope = _extract_flat_list(payload)
        meta_nodes: list[dict[str, Any]] = []
        if isinstance(payload, dict):
            meta_nodes.extend(collect_metadata_nodes(payload))
        if envelope is not None and envelope is not payload:
            meta_nodes.extend(collect_metadata_nodes(envelope))
        meta_tuple = tuple(meta_nodes)
        exchange_rate = extract_exchange_rate(meta_tuple)
        env_currency = extract_opt_currency(meta_tuple)

        default_currency = env_currency or conn.default_currency or "USD"
        catalog = CatalogItems()
        for raw_entry in raw_items:
            for entry in expand_raw_entry(
                raw_entry,
                start_index=len(catalog),
                default_currency=default_currency,
                exchange_rate=exchange_rate,
            ):
                catalog.add(entry)
        for node in (payload, envelope):
            if isinstance(node, dict):
                reject_unexpected_pagination(node, len(raw_items), len(catalog))
        return catalog.result(
            catalog_mode=conn.catalog_mode, default_currency=default_currency, secrets=secrets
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
