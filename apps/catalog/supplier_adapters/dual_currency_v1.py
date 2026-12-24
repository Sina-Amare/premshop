"""Generic adapter for dual-currency minor-unit catalog and dual-wallet feeds."""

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
    decode_json_strict,
    effective_secrets,
    entry_list,
    fetch_checked,
    no_list,
    parse_amount,
    price_str,
    read_count,
    read_id,
    read_span,
    read_stock,
    read_text,
    reject_unexpected_pagination,
)


def _parse_minor_units(raw: Any, *, max_value: Decimal = MAX_PRICE_AMOUNT) -> Decimal:
    rendered = canonical_decimal_str(raw, max_value=max_value, max_places=0)
    return Decimal(rendered)


def _price_tier(raw: Any, *, minor_units: int = 1) -> str:
    """One price of a product, where an empty text or a zero means it is not set."""
    if isinstance(raw, str) and not raw.strip():
        return ""
    minor = parse_amount(raw, max_value=MAX_PRICE_AMOUNT)
    top = MAX_PRICE_USD if minor_units > 1 else MAX_PRICE_AMOUNT
    amount = price_str(minor / minor_units, max_value=top)
    return "" if amount == "0" else amount


def _parse_quantity_prices(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for entry in raw[:50] if isinstance(raw, list) else []:
        min_qty = read_count(entry.get("minQty"), default=0) if isinstance(entry, dict) else 0
        if min_qty < 2:
            continue
        promo: dict[str, Any] = {"type": "bulk_price", "min_qty": min_qty}
        try:
            if usd := _price_tier(entry.get("priceUsdtCents", ""), minor_units=100):
                promo["unit_usd_price"] = usd
            if vnd := _price_tier(entry.get("priceVnd", "")):
                promo |= {"unit_local_price": vnd, "unit_local_currency": "VND"}
        except SupplierAdapterError:
            continue
        out.append(promo)
    return out


def _read_product(
    raw: Any, *, source_index: int, is_agent: bool
) -> NormalizedSupplierItem | UnreadableItem:
    product_id = read_id(raw.get("id")) if isinstance(raw, dict) else ""
    if not product_id:
        return UnreadableItem("id")
    if not (name := read_text(raw.get("name")).strip()[:MAX_NAME_LENGTH]):
        return UnreadableItem("name", product_id)
    stock_status, available = read_stock(raw.get("stock"))
    no_price = UnreadableItem("price", product_id, is_sold_out=stock_status == "out_of_stock")
    try:
        bot_vnd = _price_tier(raw.get("priceBotVnd"))
        ctv_vnd = _price_tier(raw.get("priceCtvVnd"))
        usdt = _price_tier(raw.get("priceUsdtCents"), minor_units=100)
    except SupplierAdapterError:
        return no_price
    vnd = (ctv_vnd if is_agent else "") or bot_vnd
    if not usdt and not vnd:
        # Zero is documented only as an unset tier/USDT marker, never as a free product price.
        return no_price

    return NormalizedSupplierItem(
        product_id=product_id,
        source_index=source_index,
        name=name,
        description=read_text(raw.get("description"), most=MAX_DESCRIPTION_LENGTH),
        product_type=read_text(raw.get("kind")).strip()[:64],
        price_amount=usdt or vnd,
        price_currency="USDT" if usdt else "VND",
        usd_equivalent_price=usdt or None,
        secondary_price_amount=vnd if usdt and vnd else None,
        secondary_price_currency="VND" if usdt and vnd else "",
        stock_status=stock_status,
        available=available,
        sold=read_count(raw.get("sold"), default=0),
        upstream_category=read_text(raw.get("categoryName")).strip()[:120],
        # On this wire format `0` is the unset default (items still carry warranty wording
        # in name/description), so only positive integers carry structured warranty days.
        structured_warranty_days=read_span(raw.get("warrantyDays"), most=3650) or None,
        promotions=_parse_quantity_prices(raw.get("quantityPrices")),
    )


def parse_dual_currency_products(
    raw_body: bytes, *, secrets: tuple[str, ...] = ()
) -> AdapterCatalogResult:
    envelope = decode_json_strict(raw_body)
    assert_no_secret_echo(envelope, secrets)
    products = entry_list(envelope.get("products")) if isinstance(envelope, dict) else None
    if products is None:
        raise no_list()
    # It decides which of the prices is ours, so nothing can be read without it.
    if not isinstance(envelope.get("agent"), bool):
        raise SupplierAdapterError("invalid_payload", detail="field:agent")
    reject_unexpected_pagination(envelope, len(products))

    catalog = CatalogItems()
    for source_index, raw_item in enumerate(products):
        if isinstance(raw_item, dict) and str(raw_item.get("visible")).lower() in ("false", "0"):
            continue
        catalog.add(_read_product(raw_item, source_index=source_index, is_agent=envelope["agent"]))
    return catalog.result(catalog_mode="full", default_currency="USDT", secrets=secrets)


def parse_dual_currency_wallet(
    raw_body: bytes, *, secrets: tuple[str, ...] = ()
) -> WalletBalanceResult:
    envelope = decode_json_strict(raw_body)
    if not isinstance(envelope, dict):
        raise no_list()
    assert_no_secret_echo(envelope, secrets)
    if not read_text(envelope.get("shop")).strip():
        raise SupplierAdapterError("invalid_payload")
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
