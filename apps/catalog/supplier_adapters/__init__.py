"""Registry of read-only generic wire-format supplier adapters."""

from __future__ import annotations

from apps.catalog.supplier_adapters.base import (
    BALANCE_FETCH_TIMEOUT_SECONDS,
    MAX_ITEMS_PER_SUPPLIER,
    MAX_PAGES,
    MAX_PRICE_AMOUNT,
    MAX_PRICE_USD,
    MAX_RESPONSE_BYTES,
    MAX_SOLD_OR_STOCK,
    MAX_TOTAL_FEED_BYTES,
    PER_REQUEST_TIMEOUT_SECONDS,
    TOTAL_FETCH_DEADLINE_SECONDS,
    USD_EQUIVALENT_CURRENCIES,
    AdapterCatalogResult,
    FetchCallable,
    NormalizedSupplierItem,
    SupplierAdapter,
    SupplierAdapterError,
    SupplierConnection,
    UpstreamResponse,
    WalletBalanceResult,
    effective_secrets,
    unescape_html,
    verify_items_json_safe,
)
from apps.catalog.supplier_adapters.buyer_envelope_v2 import (
    BuyerEnvelopeV2Adapter,
    parse_buyer_envelope_balance,
    parse_buyer_envelope_products,
)
from apps.catalog.supplier_adapters.dual_currency_v1 import (
    DualCurrencyV1Adapter,
    parse_dual_currency_products,
    parse_dual_currency_wallet,
)
from apps.catalog.supplier_adapters.flat_catalog_v1 import FlatCatalogV1Adapter
from apps.catalog.supplier_adapters.paginated_catalog_v1 import PaginatedCatalogV1Adapter
from apps.catalog.supplier_adapters.parent_detail_v1 import ParentDetailV1Adapter

ADAPTER_REGISTRY: dict[str, SupplierAdapter] = {
    "buyer_envelope_v2": BuyerEnvelopeV2Adapter(),
    "dual_currency_v1": DualCurrencyV1Adapter(),
    "flat_catalog_v1": FlatCatalogV1Adapter(),
    "paginated_catalog_v1": PaginatedCatalogV1Adapter(),
    "parent_detail_v1": ParentDetailV1Adapter(),
}


def get_adapter(name: str) -> SupplierAdapter:
    adapter = ADAPTER_REGISTRY.get(name)
    if adapter is None:
        raise SupplierAdapterError("not_configured")
    return adapter


__all__ = [
    "ADAPTER_REGISTRY",
    "BALANCE_FETCH_TIMEOUT_SECONDS",
    "MAX_ITEMS_PER_SUPPLIER",
    "MAX_PAGES",
    "MAX_PRICE_AMOUNT",
    "MAX_PRICE_USD",
    "MAX_RESPONSE_BYTES",
    "MAX_SOLD_OR_STOCK",
    "MAX_TOTAL_FEED_BYTES",
    "PER_REQUEST_TIMEOUT_SECONDS",
    "TOTAL_FETCH_DEADLINE_SECONDS",
    "USD_EQUIVALENT_CURRENCIES",
    "AdapterCatalogResult",
    "BuyerEnvelopeV2Adapter",
    "DualCurrencyV1Adapter",
    "FetchCallable",
    "FlatCatalogV1Adapter",
    "NormalizedSupplierItem",
    "PaginatedCatalogV1Adapter",
    "ParentDetailV1Adapter",
    "SupplierAdapter",
    "SupplierAdapterError",
    "SupplierConnection",
    "UpstreamResponse",
    "WalletBalanceResult",
    "effective_secrets",
    "get_adapter",
    "parse_buyer_envelope_balance",
    "parse_buyer_envelope_products",
    "parse_dual_currency_products",
    "parse_dual_currency_wallet",
    "unescape_html",
    "verify_items_json_safe",
]
