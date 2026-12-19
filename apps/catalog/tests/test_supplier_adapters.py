"""Transport hardening, generic wire-format adapters, pagination completion proofs,
contradictory-signal rejection, and public-repo privacy checks."""

from __future__ import annotations

import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings

from apps.catalog.supplier_adapters import (
    ADAPTER_REGISTRY,
    MAX_PAGES,
    SupplierAdapterError,
    SupplierConnection,
    UpstreamResponse,
    get_adapter,
    parse_buyer_envelope_balance,
    parse_dual_currency_products,
    parse_dual_currency_wallet,
)


def _conn(
    *,
    adapter: str = "paginated_catalog_v1",
    catalog_mode: str = "full",
    balance_url: str = "",
    auth_scheme: str = "header",
    auth_header: str = "X-Api-Key",
    api_key: str = "secret-test-key",
) -> SupplierConnection:
    return SupplierConnection(
        profile_key="shop-test",
        adapter=adapter,
        products_url="https://supplier.example/v1/products",
        balance_url=balance_url,
        api_key=api_key,
        auth_header=auth_header,
        auth_scheme=auth_scheme,
        catalog_mode=catalog_mode,
    )


class TestFetcherQueryAndAuthHardening:
    @pytest.mark.parametrize(
        "bad_params",
        [
            {"key": "leaked"},
            {"api_key": "leaked"},
            {"token": "leaked"},
            {"page": "1", "evil": "1"},
            {"cursor": "contains-secret-test-key"},
            {"page": "bad\r\ninject"},
        ],
    )
    def test_subprocess_fetcher_rejects_disallowed_or_secret_query_params(
        self, bad_params: dict[str, Any]
    ) -> None:
        from apps.catalog.supplier_feed import fetch_upstream_products

        resp = fetch_upstream_products(
            url="https://127.0.0.1/v1/products",
            header_name="X-Api-Key",
            api_key="secret-test-key",
            query_params=bad_params,
            timeout=2.0,
        )
        assert resp.error_code == "invalid_config"

    def test_subprocess_fetcher_rejects_unknown_auth_prefix(self) -> None:
        from apps.catalog.supplier_feed import fetch_upstream_products

        resp = fetch_upstream_products(
            url="https://127.0.0.1/v1/products",
            header_name="Authorization",
            api_key="secret-test-key",
            auth_prefix="Basic ",
            timeout=2.0,
        )
        assert resp.error_code == "invalid_config"


class TestDualCurrencyV1Adapter:
    def test_normalizes_usdt_cents_vnd_dual_and_vnd_only_items_and_wallet(self) -> None:
        payload = {
            "shop": "sample-shop",
            "agent": False,
            "products": [
                {
                    "id": "p-dual",
                    "categoryId": "cat-1",
                    "categoryName": "AI SUITE",
                    "name": "Pro Plan 1 Month",
                    "kind": "account",
                    "priceBotVnd": "125000",
                    "priceCtvVnd": "95000",
                    "priceUsdtCents": "499",
                    "quantityPrices": [
                        {"minQty": 5, "priceVnd": "110000", "priceUsdtCents": "450"}
                    ],
                    "stock": 7,
                    "sold": 12,
                    "warrantyDays": 30,
                    "visible": True,
                    "description": "Includes support.",
                },
                {
                    "id": "p-vnd-only",
                    "categoryId": None,
                    "categoryName": "",
                    "name": "Local Only Plan",
                    "kind": "manual",
                    "priceBotVnd": "79000",
                    "priceCtvVnd": "0",
                    "priceUsdtCents": "0",
                    "quantityPrices": [],
                    "stock": 0,
                    "sold": 2,
                    "warrantyDays": 0,
                    "visible": True,
                    "description": "Local currency only.",
                },
                {
                    "id": "p-hidden",
                    "categoryId": None,
                    "categoryName": "",
                    "name": "Hidden Draft",
                    "kind": "account",
                    "priceBotVnd": "10000",
                    "priceCtvVnd": "0",
                    "priceUsdtCents": "100",
                    "quantityPrices": [],
                    "stock": 1,
                    "sold": 0,
                    "warrantyDays": 0,
                    "visible": False,
                    "description": "",
                },
            ],
        }
        result = parse_dual_currency_products(json.dumps(payload).encode(), secrets=("s-key",))
        assert result.is_complete is True
        assert result.catalog_mode == "full"
        assert result.currency == "MIXED"
        assert len(result.items) == 2

        dual = result.items[0]
        assert dual.product_id == "p-dual"
        assert dual.price_amount == "4.99"
        assert dual.price_currency == "USDT"
        assert dual.usd_equivalent_price == "4.99"
        assert dual.secondary_price_amount == "125000"
        assert dual.secondary_price_currency == "VND"
        assert dual.structured_warranty_days == 30
        assert dual.stock_status == "in_stock"
        assert dual.available == 7
        assert dual.promotions == [
            {
                "type": "bulk_price",
                "min_qty": 5,
                "unit_usd_price": "4.5",
                "unit_local_price": "110000",
                "unit_local_currency": "VND",
            }
        ]

        vnd_only = result.items[1]
        assert vnd_only.product_id == "p-vnd-only"
        assert vnd_only.price_amount == "79000"
        assert vnd_only.price_currency == "VND"
        assert vnd_only.usd_equivalent_price is None
        assert vnd_only.secondary_price_amount is None
        assert vnd_only.stock_status == "out_of_stock"
        assert vnd_only.structured_warranty_days is None

        wallet = parse_dual_currency_wallet(
            json.dumps(
                {"shop": "sample-shop", "vndMinor": "150000", "usdtMicro": "12500000"}
            ).encode(),
            secrets=("s-key",),
        )
        assert wallet.amount == Decimal("12.500000")
        assert wallet.currency == "USDT"
        assert wallet.secondary_amount == Decimal("150000")
        assert wallet.secondary_currency == "VND"

    def test_balance_secret_echo_is_rejected(self) -> None:
        with pytest.raises(SupplierAdapterError) as exc:
            parse_buyer_envelope_balance(
                json.dumps(
                    {
                        "success": True,
                        "lang": "en",
                        "currency": "USD",
                        "balance": 10,
                        "note": "secret-leak",
                    }
                ).encode(),
                secrets=("secret-leak",),
            )
        assert exc.value.code == "secret_echoed"

    def test_buyer_envelope_balance_parses_six_decimals(self) -> None:
        bal = parse_buyer_envelope_balance(
            json.dumps(
                {"success": True, "lang": "en", "currency": "USD", "balance": 18.259259}
            ).encode(),
            secrets=("k",),
        )
        assert bal.amount == Decimal("18.259259")
        assert bal.currency == "USD"


class TestPaginatedCatalogV1CompletionAndModes:
    def _page_item(self, idx: int, *, currency: str = "USD", price: str = "5.00") -> dict[str, Any]:
        return {
            "id": f"prod-{idx}",
            "name": f"Offer {idx}",
            "description": "Details",
            "price": price,
            "currency": currency,
            "available": 3,
            "sold": idx,
            "duration_days": 30,
            "access_type": "private",
            "min_quantity": 2,
            "region": "Global",
        }

    def test_cursor_pagination_collects_all_pages_and_proves_completion(self) -> None:
        pages = [
            {
                "items": [self._page_item(1), self._page_item(2)],
                "has_more": True,
                "next_cursor": "c2",
                "total": 3,
            },
            {
                "items": [self._page_item(3)],
                "has_more": False,
                "next_cursor": None,
                "total": 3,
            },
        ]
        seen_queries: list[Any] = []

        def fake_fetch(**kwargs: Any) -> UpstreamResponse:
            seen_queries.append(kwargs.get("query_params"))
            idx = 0 if kwargs.get("query_params") is None else 1
            return UpstreamResponse(status=200, body=json.dumps(pages[idx]).encode())

        result = get_adapter("paginated_catalog_v1").fetch_catalog(
            _conn(), fetcher=fake_fetch, deadline=time.monotonic() + 30.0
        )
        assert result.is_complete is True
        assert result.pages_fetched == 2
        assert [it.product_id for it in result.items] == ["prod-1", "prod-2", "prod-3"]
        assert result.items[0].min_quantity == 2
        assert result.items[0].duration_label == "1m"
        assert result.items[0].access_type == "private"
        assert seen_queries == [None, {"cursor": "c2"}]

    @pytest.mark.parametrize(
        "pages",
        [
            # has_more=False while total > collected
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "has_more": False,
                    "total": 5,
                }
            ],
            # has_more=True with empty items
            [{"items": [], "has_more": True, "next_cursor": "c2"}],
            # has_more=True with missing cursor and no total_pages
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "has_more": True,
                }
            ],
            # has_more=False with non-empty next_cursor
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "has_more": False,
                    "next_cursor": "c2",
                }
            ],
            # has_more=False while page < total_pages
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "page": 1,
                    "total_pages": 3,
                    "has_more": False,
                }
            ],
            # total changes incompatibly between page 1 and page 2
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "page": 1,
                    "total_pages": 2,
                    "total": 2,
                },
                {
                    "items": [{"id": "b", "name": "B", "price": "2", "currency": "USD"}],
                    "page": 2,
                    "total_pages": 2,
                    "total": 5,
                },
            ],
            # Repeating cursor cycle
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "has_more": True,
                    "next_cursor": "loop",
                },
                {
                    "items": [{"id": "b", "name": "B", "price": "2", "currency": "USD"}],
                    "has_more": True,
                    "next_cursor": "loop",
                },
            ],
            # Cross-page duplicate product_id
            [
                {
                    "items": [{"id": "dup", "name": "A", "price": "1", "currency": "USD"}],
                    "has_more": True,
                    "next_cursor": "c2",
                },
                {
                    "items": [{"id": "dup", "name": "A", "price": "1", "currency": "USD"}],
                    "has_more": False,
                },
            ],
            # In-stock-only empty items with contradictory total > 0
            [{"items": [], "has_more": False, "total": 4}],
        ],
    )
    def test_contradictory_completion_signals_fail_closed(
        self, pages: list[dict[str, Any]]
    ) -> None:
        calls = 0

        def fake_fetch(**_kwargs: Any) -> UpstreamResponse:
            nonlocal calls
            body = json.dumps(pages[min(calls, len(pages) - 1)]).encode()
            calls += 1
            return UpstreamResponse(status=200, body=body)

        with pytest.raises(SupplierAdapterError) as exc:
            get_adapter("paginated_catalog_v1").fetch_catalog(
                _conn(catalog_mode="in_stock_only"),
                fetcher=fake_fetch,
                deadline=time.monotonic() + 30.0,
            )
        assert exc.value.code == "incomplete_feed"

    def test_exceeding_max_pages_fails_closed(self) -> None:
        counter = 0

        def fake_fetch(**_kwargs: Any) -> UpstreamResponse:
            nonlocal counter
            counter += 1
            payload = {
                "items": [
                    {"id": f"p-{counter}", "name": f"P {counter}", "price": "1", "currency": "USD"}
                ],
                "has_more": True,
                "next_cursor": f"c-{counter + 1}",
            }
            return UpstreamResponse(status=200, body=json.dumps(payload).encode())

        with pytest.raises(SupplierAdapterError) as exc:
            get_adapter("paginated_catalog_v1").fetch_catalog(
                _conn(), fetcher=fake_fetch, deadline=time.monotonic() + 30.0
            )
        assert exc.value.code == "incomplete_feed"
        assert counter == MAX_PAGES

    def test_exhausted_cumulative_deadline_fails_with_timeout(self) -> None:
        def fake_fetch(**_kwargs: Any) -> UpstreamResponse:
            return UpstreamResponse(status=200, body=b"{}")

        with pytest.raises(SupplierAdapterError) as exc:
            get_adapter("paginated_catalog_v1").fetch_catalog(
                _conn(), fetcher=fake_fetch, deadline=time.monotonic() - 1.0
            )
        assert exc.value.code == "timeout"

    def test_legitimately_empty_in_stock_only_catalog_succeeds_while_full_fails_empty(self) -> None:
        empty_body = json.dumps(
            {"items": [], "has_more": False, "total": 0, "currency": "USD"}
        ).encode()

        def fake_fetch(**_kwargs: Any) -> UpstreamResponse:
            return UpstreamResponse(status=200, body=empty_body)

        res_stock = get_adapter("paginated_catalog_v1").fetch_catalog(
            _conn(catalog_mode="in_stock_only"),
            fetcher=fake_fetch,
            deadline=time.monotonic() + 30.0,
        )
        assert res_stock.is_complete is True
        assert res_stock.catalog_mode == "in_stock_only"
        assert res_stock.items == []

        with pytest.raises(SupplierAdapterError) as exc:
            get_adapter("paginated_catalog_v1").fetch_catalog(
                _conn(catalog_mode="full"),
                fetcher=fake_fetch,
                deadline=time.monotonic() + 30.0,
            )
        assert exc.value.code == "empty_feed"


def test_public_code_contains_no_private_vendor_identifiers() -> None:
    """Adapter names and public supplier modules stay strictly generic."""
    assert set(ADAPTER_REGISTRY.keys()) == {
        "buyer_envelope_v2",
        "dual_currency_v1",
        "paginated_catalog_v1",
    }
    root = Path(settings.BASE_DIR)
    forbidden = (
        "canboso",
        "tfymmo",
        "dt2811",
        "dtstore",
        "cheapluxury",
        "dollarstore24",
        "light-store",
        "telegram-buyer",
    )
    targets = [
        root / ".env.example",
        root / "config" / "settings" / "base.py",
        root / "apps" / "catalog" / "_supplier_fetch.py",
        root / "apps" / "catalog" / "supplier_queue.py",
        root / "apps" / "catalog" / "supplier_feed.py",
        root / "apps" / "catalog" / "supplier_admin.py",
        root / "static" / "js" / "supplier-catalog.js",
        root / "static" / "css" / "admin-experience.css",
        root / "docs" / "decisions" / "0014-deliberate-simplifications.md",
        root / "docs" / "runbooks" / "deploy.md",
        root / "docs" / "runbooks" / "rollback.md",
        root / "docs" / "runbooks" / "restore.md",
        *(root / "templates" / "admin" / "catalog").glob("*supplier*.html"),
        *(root / "apps" / "catalog" / "supplier_adapters").glob("*.py"),
    ]
    for path in targets:
        text = path.read_text(encoding="utf-8").lower()
        for token in forbidden:
            assert token not in text, f"private supplier string {token!r} leaked into {path}"
