"""Generic adapter for single-shot `{success, lang, walletCurrency, products}` feeds."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from apps.catalog.supplier_adapters.base import (
    BALANCE_FETCH_TIMEOUT_SECONDS,
    MAX_DESCRIPTION_LENGTH,
    MAX_NAME_LENGTH,
    MAX_PRICE_AMOUNT,
    MAX_PRICE_USD,
    AdapterCatalogResult,
    CatalogItems,
    FetchCallable,
    NormalizedSupplierItem,
    SupplierAdapterError,
    SupplierConnection,
    UnreadableItem,
    WalletBalanceResult,
    assert_no_secret_echo,
    canonical_decimal_str,
    clean_currency,
    decode_json_strict,
    duration_label_from_fields,
    effective_secrets,
    entry_list,
    fetch_checked,
    no_list,
    price_str,
    read_count,
    read_id,
    read_stock,
    read_text,
    reject_unexpected_pagination,
    whitelist_promotions,
    whitelist_requirements,
)


def _read_product(raw: Any, *, source_index: int) -> NormalizedSupplierItem | UnreadableItem:
    product_id = read_id(raw.get("productId")) if isinstance(raw, dict) else ""
    if not product_id:
        return UnreadableItem("id")
    if not (name := read_text(raw.get("name")).strip()[:MAX_NAME_LENGTH]):
        return UnreadableItem("name", product_id)
    availability = raw.get("availability")
    if not isinstance(availability, dict):
        availability = {}
    # On this wire format an empty count is a product that is delivered by hand.
    if availability.get("available", "") is None:
        stock_status, available = "manual", None
    else:
        stock_status, available = read_stock(availability.get("available"))
    is_sold_out = stock_status == "out_of_stock"
    price = raw.get("price")
    if not isinstance(price, dict):
        return UnreadableItem("price", product_id, is_sold_out=is_sold_out)
    if price.get("currency") != "USD":
        return UnreadableItem("currency", product_id, is_sold_out=is_sold_out)
    try:
        price_amount = price_str(price.get("amount"), max_value=MAX_PRICE_USD)
    except SupplierAdapterError:
        return UnreadableItem("price", product_id, is_sold_out=is_sold_out)

    requirements = whitelist_requirements(raw.get("purchaseRequirements"))
    return NormalizedSupplierItem(
        product_id=product_id,
        source_index=source_index,
        name=name,
        description=read_text(raw.get("description"), most=MAX_DESCRIPTION_LENGTH),
        product_type=read_text(raw.get("productType")).strip()[:64],
        price_amount=price_amount,
        price_currency="USD",
        usd_equivalent_price=price_amount,
        stock_status=stock_status,
        available=available,
        sold=read_count(availability.get("sold"), default=0),
        duration_label=duration_label_from_fields(None, requirements),
        min_quantity=requirements.get("quantity_fixed", 1),
        promotions=whitelist_promotions(raw.get("promotions")),
        purchase_requirements=requirements,
    )


def parse_buyer_envelope_products(
    raw_body: bytes, *, secrets: tuple[str, ...] = ()
) -> AdapterCatalogResult:
    envelope = decode_json_strict(raw_body)
    assert_no_secret_echo(envelope, secrets)
    products = entry_list(envelope.get("products")) if isinstance(envelope, dict) else None
    if products is None:
        raise no_list()
    if envelope.get("success") is not True:
        raise SupplierAdapterError("invalid_payload", detail="not_success")
    if envelope.get("walletCurrency") != "USD":
        raise SupplierAdapterError("invalid_payload", detail="field:currency")
    reject_unexpected_pagination(envelope, len(products))

    catalog = CatalogItems()
    for source_index, raw_item in enumerate(products):
        catalog.add(_read_product(raw_item, source_index=source_index))
    return catalog.result(
        catalog_mode="full",
        default_currency="USD",
        secrets=secrets,
        source_lang=read_text(envelope.get("lang")).strip()[:16],
    )


def parse_buyer_envelope_balance(
    raw_body: bytes, *, secrets: tuple[str, ...] = ()
) -> WalletBalanceResult:
    envelope = decode_json_strict(raw_body)
    if not isinstance(envelope, dict) or envelope.get("success") is not True:
        raise SupplierAdapterError("invalid_payload", detail="not_success")
    assert_no_secret_echo(envelope, secrets)
    currency = clean_currency(envelope.get("currency"))
    amount_str = canonical_decimal_str(
        envelope.get("balance"), max_value=MAX_PRICE_AMOUNT, max_places=6
    )
    return WalletBalanceResult(amount=Decimal(amount_str), currency=currency)


class BuyerEnvelopeV2Adapter:
    name = "buyer_envelope_v2"
    default_catalog_mode = "full"

    def fetch_catalog(
        self,
        conn: SupplierConnection,
        *,
        fetcher: FetchCallable,
        deadline: float,
        all_secrets: tuple[str, ...] = (),
    ) -> AdapterCatalogResult:
        if conn.catalog_mode != "full":
            raise SupplierAdapterError("invalid_config")
        body = fetch_checked(conn, fetcher=fetcher, url=conn.products_url, deadline=deadline)
        return parse_buyer_envelope_products(body, secrets=effective_secrets(conn, all_secrets))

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
        body = fetch_checked(
            conn,
            fetcher=fetcher,
            url=conn.balance_url,
            deadline=deadline,
            timeout_cap=BALANCE_FETCH_TIMEOUT_SECONDS,
        )
        return parse_buyer_envelope_balance(body, secrets=effective_secrets(conn, all_secrets))
