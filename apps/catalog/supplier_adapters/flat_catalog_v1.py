"""Generic single-response read-only catalog adapter for unpaginated JSON feeds.

Accepts bare JSON arrays or single-response envelopes (`services`, `products`,
`items`, `data`) while failing closed if any pagination continuation signal or
count mismatch appears. Supports both `full` and `in_stock_only` catalog modes.
"""

from __future__ import annotations

from typing import Any

from apps.catalog.supplier_adapters.base import (
    MAX_ITEMS_PER_SUPPLIER,
    AdapterCatalogResult,
    FetchCallable,
    NormalizedSupplierItem,
    SupplierAdapterError,
    SupplierConnection,
    WalletBalanceResult,
    assert_no_secret_echo,
    clean_currency,
    collect_metadata_nodes,
    decode_json_strict,
    effective_secrets,
    fetch_checked,
    reject_unexpected_pagination,
    verify_items_json_safe,
)
from apps.catalog.supplier_adapters.structured_items import (
    expand_raw_entry,
    extract_exchange_rate,
    fetch_structured_balance,
)


def _extract_flat_list(payload: Any) -> tuple[list[Any], dict[str, Any] | None, str]:
    if isinstance(payload, list):
        return payload, None, ""
    if not isinstance(payload, dict):
        raise SupplierAdapterError("invalid_payload")
    default_currency = ""
    if isinstance(payload.get("currency"), str) and payload["currency"].strip():
        default_currency = clean_currency(payload["currency"])
    # Prefer flat offer lists (`services`) over grouped lists when both appear.
    for key in ("services", "products", "items", "data"):
        if key in payload:
            raw = payload[key]
            if isinstance(raw, list):
                return raw, payload, default_currency
            if key == "data" and isinstance(raw, dict):
                if (
                    not default_currency
                    and isinstance(raw.get("currency"), str)
                    and raw["currency"].strip()
                ):
                    default_currency = clean_currency(raw["currency"])
                for inner_key in ("services", "products", "items", "data"):
                    if inner_key in raw and isinstance(raw[inner_key], list):
                        return raw[inner_key], raw, default_currency
    raise SupplierAdapterError("invalid_payload")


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
        catalog_mode = conn.catalog_mode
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

        raw_items, envelope, env_currency = _extract_flat_list(payload)
        meta_nodes: list[dict[str, Any]] = []
        if isinstance(payload, dict):
            reject_unexpected_pagination(payload, len(raw_items))
            meta_nodes.extend(collect_metadata_nodes(payload))
        if envelope is not None and envelope is not payload:
            reject_unexpected_pagination(envelope, len(raw_items))
            meta_nodes.extend(collect_metadata_nodes(envelope))
        exchange_rate = extract_exchange_rate(tuple(meta_nodes))

        default_currency = env_currency or conn.default_currency or "USD"
        collected: list[NormalizedSupplierItem] = []
        seen_ids: set[str] = set()
        currencies: set[str] = set()

        for raw_entry in raw_items:
            expanded = expand_raw_entry(
                raw_entry,
                start_index=len(collected),
                default_currency=default_currency,
                exchange_rate=exchange_rate,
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
                    pages_fetched=1,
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
            pages_fetched=1,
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
