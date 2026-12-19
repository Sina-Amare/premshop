"""Generic adapter for dual-currency minor-unit catalog and dual-wallet feeds."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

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
    decode_json_strict,
    effective_secrets,
    fetch_checked,
    opt_nonneg_int,
    reject_unexpected_pagination,
    validate_safe_text,
    verify_items_json_safe,
)


def _parse_minor_units(raw: Any, *, max_value: Decimal = MAX_PRICE_AMOUNT) -> Decimal:
    rendered = canonical_decimal_str(raw, max_value=max_value, max_places=0)
    return Decimal(rendered)


def _parse_optional_minor_units(raw: Any, *, max_value: Decimal = MAX_PRICE_AMOUNT) -> Decimal:
    """Parse a required string/int minor-unit tier field where empty string means unset (`0`)."""
    if isinstance(raw, str) and raw.strip() == "":
        return Decimal("0")
    return _parse_minor_units(raw, max_value=max_value)


def _parse_quantity_prices(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 50:
        raise SupplierAdapterError("invalid_payload")
    out: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise SupplierAdapterError("invalid_payload")
        min_qty = opt_nonneg_int(entry.get("minQty"), max_value=10_000)
        if min_qty is None or min_qty < 2:
            raise SupplierAdapterError("invalid_payload")
        promo: dict[str, Any] = {"type": "bulk_price", "min_qty": min_qty}
        raw_cents = entry.get("priceUsdtCents")
        if raw_cents is not None and str(raw_cents).strip() != "":
            cents = _parse_minor_units(raw_cents, max_value=MAX_PRICE_USD * Decimal("100"))
            if cents > 0:
                promo["unit_usd_price"] = canonical_decimal_str(
                    cents / Decimal("100"), max_value=MAX_PRICE_USD, max_places=4
                )
        raw_vnd = entry.get("priceVnd")
        if raw_vnd is not None and str(raw_vnd).strip() != "":
            vnd = _parse_minor_units(raw_vnd)
            if vnd > 0:
                promo["unit_local_price"] = str(int(vnd))
                promo["unit_local_currency"] = "VND"
        out.append(promo)
    return out


def parse_dual_currency_products(
    raw_body: bytes, *, secrets: tuple[str, ...] = ()
) -> AdapterCatalogResult:
    envelope = decode_json_strict(raw_body)
    if not isinstance(envelope, dict):
        raise SupplierAdapterError("invalid_payload")

    raw_shop = envelope.get("shop")
    if not isinstance(raw_shop, str) or not raw_shop.strip() or len(raw_shop.strip()) > 128:
        raise SupplierAdapterError("invalid_payload")
    validate_safe_text(raw_shop.strip())

    if "agent" not in envelope or not isinstance(envelope["agent"], bool):
        raise SupplierAdapterError("invalid_payload")
    raw_agent = envelope["agent"]

    products = envelope.get("products")
    if not isinstance(products, list):
        raise SupplierAdapterError("invalid_payload")

    assert_no_secret_echo(envelope, secrets)
    reject_unexpected_pagination(envelope, len(products))

    seen_ids: set[str] = set()
    cleaned_items: list[NormalizedSupplierItem] = []
    currencies: set[str] = set()

    for source_index, raw_item in enumerate(products):
        if not isinstance(raw_item, dict):
            raise SupplierAdapterError("invalid_payload")
        if "visible" not in raw_item or not isinstance(raw_item["visible"], bool):
            raise SupplierAdapterError("invalid_payload")
        visible = raw_item["visible"]
        if not visible:
            continue

        raw_id = raw_item.get("id")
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

        raw_cat = raw_item.get("categoryName", "")
        if raw_cat is None:
            upstream_category = ""
        elif isinstance(raw_cat, str) and len(raw_cat) <= 120:
            upstream_category = validate_safe_text(raw_cat.strip())
        else:
            raise SupplierAdapterError("invalid_payload")

        raw_kind = raw_item.get("kind")
        if not isinstance(raw_kind, str) or not raw_kind.strip() or len(raw_kind.strip()) > 64:
            raise SupplierAdapterError("invalid_payload")
        product_type = validate_safe_text(raw_kind.strip())

        for required_price_key in ("priceBotVnd", "priceCtvVnd", "priceUsdtCents"):
            if required_price_key not in raw_item or raw_item[required_price_key] is None:
                raise SupplierAdapterError("invalid_payload")
        bot_vnd = _parse_optional_minor_units(raw_item["priceBotVnd"])
        ctv_vnd = _parse_optional_minor_units(raw_item["priceCtvVnd"])
        usdt_cents = _parse_optional_minor_units(
            raw_item["priceUsdtCents"], max_value=MAX_PRICE_USD * Decimal("100")
        )
        effective_vnd = ctv_vnd if (raw_agent and ctv_vnd > 0) else bot_vnd

        if usdt_cents > 0:
            usdt_str = canonical_decimal_str(
                usdt_cents / Decimal("100"), max_value=MAX_PRICE_USD, max_places=4
            )
            price_amount = usdt_str
            price_currency = "USDT"
            usd_equivalent_price: str | None = usdt_str
            secondary_amount = str(int(effective_vnd)) if effective_vnd > 0 else None
            secondary_currency = "VND" if effective_vnd > 0 else ""
        elif effective_vnd > 0:
            price_amount = str(int(effective_vnd))
            price_currency = "VND"
            usd_equivalent_price = None
            secondary_amount = None
            secondary_currency = ""
        else:
            # Zero is documented only as an unset tier/USDT marker, never as a free product price.
            raise SupplierAdapterError("invalid_payload")

        currencies.add(price_currency)

        if "stock" not in raw_item or raw_item["stock"] is None:
            raise SupplierAdapterError("invalid_payload")
        stock_int = opt_nonneg_int(raw_item["stock"], max_value=MAX_SOLD_OR_STOCK)
        if stock_int is None:
            raise SupplierAdapterError("invalid_payload")
        if stock_int == 0:
            stock_status = "out_of_stock"
            available: int | None = 0
        else:
            stock_status = "in_stock"
            available = stock_int

        if "sold" not in raw_item or raw_item["sold"] is None:
            raise SupplierAdapterError("invalid_payload")
        sold = opt_nonneg_int(raw_item["sold"])
        if sold is None:
            raise SupplierAdapterError("invalid_payload")

        if "warrantyDays" not in raw_item or raw_item["warrantyDays"] is None:
            raise SupplierAdapterError("invalid_payload")
        raw_warranty = opt_nonneg_int(raw_item["warrantyDays"], max_value=3650)
        # On this wire format `0` is the unset default (items still carry warranty wording
        # in name/description), so only positive integers carry structured warranty days.
        structured_warranty_days = raw_warranty if (raw_warranty and raw_warranty > 0) else None

        promotions = _parse_quantity_prices(raw_item.get("quantityPrices"))

        cleaned_items.append(
            NormalizedSupplierItem(
                product_id=product_id,
                source_index=source_index,
                name=name,
                description=description,
                product_type=product_type,
                price_amount=price_amount,
                price_currency=price_currency,
                usd_equivalent_price=usd_equivalent_price,
                secondary_price_amount=secondary_amount,
                secondary_price_currency=secondary_currency,
                stock_status=stock_status,
                available=available,
                sold=sold,
                upstream_category=upstream_category,
                structured_warranty_days=structured_warranty_days,
                promotions=promotions,
            )
        )

    if not cleaned_items:
        raise SupplierAdapterError("empty_feed")

    verify_items_json_safe(cleaned_items, secrets)
    summary_currency = next(iter(currencies)) if len(currencies) == 1 else "MIXED"
    return AdapterCatalogResult(
        items=cleaned_items,
        catalog_mode="full",
        is_complete=True,
        currency=summary_currency,
        source_lang="",
        pages_fetched=1,
    )


def parse_dual_currency_wallet(
    raw_body: bytes, *, secrets: tuple[str, ...] = ()
) -> WalletBalanceResult:
    envelope = decode_json_strict(raw_body)
    if not isinstance(envelope, dict):
        raise SupplierAdapterError("invalid_payload")
    assert_no_secret_echo(envelope, secrets)
    raw_shop = envelope.get("shop")
    if not isinstance(raw_shop, str) or not raw_shop.strip() or len(raw_shop.strip()) > 128:
        raise SupplierAdapterError("invalid_payload")
    validate_safe_text(raw_shop.strip())
    if "vndMinor" not in envelope or "usdtMicro" not in envelope:
        raise SupplierAdapterError("invalid_payload")
    vnd_minor = _parse_minor_units(envelope["vndMinor"])
    usdt_micro = _parse_minor_units(
        envelope["usdtMicro"], max_value=MAX_PRICE_AMOUNT * Decimal("1000000")
    )
    usdt_major = (usdt_micro / Decimal("1000000")).quantize(Decimal("0.000001"))
    if usdt_major > 0 or vnd_minor == 0:
        return WalletBalanceResult(
            amount=usdt_major,
            currency="USDT",
            secondary_amount=vnd_minor if vnd_minor > 0 else None,
            secondary_currency="VND" if vnd_minor > 0 else "",
        )
    return WalletBalanceResult(
        amount=vnd_minor,
        currency="VND",
        secondary_amount=usdt_major,
        secondary_currency="USDT",
    )


class DualCurrencyV1Adapter:
    name = "dual_currency_v1"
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
        return parse_dual_currency_products(body, secrets=effective_secrets(conn, all_secrets))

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
        return parse_dual_currency_wallet(body, secrets=effective_secrets(conn, all_secrets))
