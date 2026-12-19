"""Generic adapter for single-shot `{success, lang, walletCurrency, products}` feeds."""

from __future__ import annotations

from decimal import Decimal

from apps.catalog.supplier_adapters.base import (
    BALANCE_FETCH_TIMEOUT_SECONDS,
    MAX_PRICE_AMOUNT,
    MAX_PRICE_USD,
    MAX_SOLD_OR_STOCK,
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
    reject_unexpected_pagination,
    validate_safe_text,
    verify_items_json_safe,
    whitelist_promotions,
    whitelist_requirements,
)


def parse_buyer_envelope_products(
    raw_body: bytes, *, secrets: tuple[str, ...] = ()
) -> AdapterCatalogResult:
    envelope = decode_json_strict(raw_body)
    if not isinstance(envelope, dict) or envelope.get("success") is not True:
        raise SupplierAdapterError("invalid_payload")

    currency = envelope.get("walletCurrency")
    if currency != "USD":
        raise SupplierAdapterError("invalid_payload")

    source_lang = envelope.get("lang", "")
    if not isinstance(source_lang, str) or len(source_lang) > 16:
        raise SupplierAdapterError("invalid_payload")
    source_lang = validate_safe_text(source_lang).strip()

    products = envelope.get("products")
    if not isinstance(products, list):
        raise SupplierAdapterError("invalid_payload")

    reject_unexpected_pagination(envelope, len(products))

    if len(products) == 0:
        raise SupplierAdapterError("empty_feed")

    assert_no_secret_echo(envelope, secrets)

    seen_ids: set[str] = set()
    cleaned_items: list[NormalizedSupplierItem] = []
    for source_index, raw_item in enumerate(products):
        if not isinstance(raw_item, dict):
            raise SupplierAdapterError("invalid_payload")
        raw_id = raw_item.get("productId")
        if not isinstance(raw_id, str) or not raw_id.strip() or len(raw_id.strip()) > 128:
            raise SupplierAdapterError("invalid_payload")
        product_id = validate_safe_text(raw_id.strip())
        if product_id in seen_ids:
            raise SupplierAdapterError("invalid_payload")
        seen_ids.add(product_id)

        raw_name = raw_item.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name.strip()) > 500:
            raise SupplierAdapterError("invalid_payload")
        name = validate_safe_text(raw_name.strip())

        raw_desc = raw_item.get("description", "")
        if raw_desc is None:
            description = ""
        elif isinstance(raw_desc, str) and len(raw_desc) <= 20_000:
            description = validate_safe_text(raw_desc)
        else:
            raise SupplierAdapterError("invalid_payload")

        raw_type = raw_item.get("productType")
        if not isinstance(raw_type, str) or not raw_type.strip() or len(raw_type.strip()) > 64:
            raise SupplierAdapterError("invalid_payload")
        product_type = validate_safe_text(raw_type.strip())

        price = raw_item.get("price")
        if not isinstance(price, dict) or price.get("currency") != currency:
            raise SupplierAdapterError("invalid_payload")
        price_amount = canonical_decimal_str(price.get("amount"), max_value=MAX_PRICE_USD)

        availability = raw_item.get("availability")
        if not isinstance(availability, dict):
            raise SupplierAdapterError("invalid_payload")
        if "available" not in availability:
            stock_status = "unknown"
            available: int | None = None
        else:
            raw_avail = availability["available"]
            if raw_avail is None:
                stock_status = "manual"
                available = None
            elif isinstance(raw_avail, bool) or not isinstance(raw_avail, int):
                raise SupplierAdapterError("invalid_payload")
            elif raw_avail < 0 or raw_avail > MAX_SOLD_OR_STOCK:
                raise SupplierAdapterError("invalid_payload")
            elif raw_avail == 0:
                stock_status = "out_of_stock"
                available = 0
            else:
                stock_status = "in_stock"
                available = raw_avail

        sold = opt_nonneg_int(availability.get("sold", 0))
        if sold is None:
            sold = 0

        promotions = whitelist_promotions(raw_item.get("promotions"))
        requirements = whitelist_requirements(raw_item.get("purchaseRequirements"))
        min_qty = int(requirements.get("quantity_fixed", 1))
        duration_label = duration_label_from_fields(None, requirements)

        cleaned_items.append(
            NormalizedSupplierItem(
                product_id=product_id,
                source_index=source_index,
                name=name,
                description=description,
                product_type=product_type,
                price_amount=price_amount,
                price_currency=currency,
                usd_equivalent_price=price_amount,
                stock_status=stock_status,
                available=available,
                sold=sold,
                duration_label=duration_label,
                min_quantity=min_qty,
                promotions=promotions,
                purchase_requirements=requirements,
            )
        )

    verify_items_json_safe(cleaned_items, secrets)
    return AdapterCatalogResult(
        items=cleaned_items,
        catalog_mode="full",
        is_complete=True,
        currency=currency,
        source_lang=source_lang,
        pages_fetched=1,
    )


def parse_buyer_envelope_balance(
    raw_body: bytes, *, secrets: tuple[str, ...] = ()
) -> WalletBalanceResult:
    envelope = decode_json_strict(raw_body)
    if not isinstance(envelope, dict) or envelope.get("success") is not True:
        raise SupplierAdapterError("invalid_payload")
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
