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
    parse_buyer_envelope_products,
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

    @pytest.mark.parametrize(
        "mutator",
        [
            lambda p: p.pop("shop"),
            lambda p: p.pop("agent"),
            lambda p: p["products"][0].pop("visible"),
            lambda p: p["products"][0].pop("priceBotVnd"),
            lambda p: p["products"][0].pop("priceCtvVnd"),
            lambda p: p["products"][0].pop("priceUsdtCents"),
            lambda p: p["products"][0].pop("stock"),
            lambda p: p["products"][0].pop("sold"),
            lambda p: p["products"][0].pop("warrantyDays"),
            lambda p: p["products"][0].update(
                {"priceBotVnd": "0", "priceCtvVnd": "0", "priceUsdtCents": "0"}
            ),
            lambda p: p["products"][0].update(
                {"priceBotVnd": "", "priceCtvVnd": "", "priceUsdtCents": ""}
            ),
        ],
    )
    def test_dual_currency_rejects_missing_required_fields_or_fabricated_zero_price(
        self, mutator: Any
    ) -> None:
        payload = {
            "shop": "sample-shop",
            "agent": False,
            "products": [
                {
                    "id": "p-1",
                    "categoryId": None,
                    "categoryName": "",
                    "name": "Plan One",
                    "kind": "account",
                    "priceBotVnd": "79000",
                    "priceCtvVnd": "0",
                    "priceUsdtCents": "0",
                    "quantityPrices": [],
                    "stock": 5,
                    "sold": 1,
                    "warrantyDays": 0,
                    "visible": True,
                    "description": "Valid item",
                }
            ],
        }
        mutator(payload)
        with pytest.raises(SupplierAdapterError) as exc:
            parse_dual_currency_products(json.dumps(payload).encode())
        assert exc.value.code == "invalid_payload"

    def test_dual_currency_accepts_empty_string_unset_optional_price_tiers(self) -> None:
        payload = {
            "shop": "sample-shop",
            "agent": False,
            "products": [
                {
                    "id": "p-usdt",
                    "categoryId": "c1",
                    "categoryName": "AI",
                    "name": "Dual Empty CTV",
                    "kind": "account",
                    "priceBotVnd": "1100000",
                    "priceCtvVnd": "",
                    "priceUsdtCents": "4300",
                    "quantityPrices": [],
                    "stock": 2,
                    "sold": 5,
                    "warrantyDays": 90,
                    "visible": True,
                    "description": "Unset CTV tier as empty string",
                },
                {
                    "id": "p-vnd",
                    "categoryId": "c1",
                    "categoryName": "AI",
                    "name": "VND Empty USDT",
                    "kind": "account",
                    "priceBotVnd": "85000",
                    "priceCtvVnd": "",
                    "priceUsdtCents": "",
                    "quantityPrices": [],
                    "stock": 1,
                    "sold": 0,
                    "warrantyDays": 0,
                    "visible": True,
                    "description": "Unset USDT and CTV as empty strings",
                },
            ],
        }
        res = parse_dual_currency_products(json.dumps(payload).encode())
        assert res.is_complete is True
        assert res.currency == "MIXED"
        assert res.items[0].price_amount == "43"
        assert res.items[0].price_currency == "USDT"
        assert res.items[0].secondary_price_amount == "1100000"
        assert res.items[0].secondary_price_currency == "VND"
        assert res.items[1].price_amount == "85000"
        assert res.items[1].price_currency == "VND"
        assert res.items[1].usd_equivalent_price is None

    def test_dual_currency_wallet_requires_shop(self) -> None:
        with pytest.raises(SupplierAdapterError) as exc:
            parse_dual_currency_wallet(
                json.dumps({"vndMinor": "1000", "usdtMicro": "1000000"}).encode()
            )
        assert exc.value.code == "invalid_payload"

    @pytest.mark.parametrize("adapter_name", ["buyer_envelope_v2", "dual_currency_v1"])
    def test_single_shot_adapters_reject_in_stock_only_mode_in_settings_and_adapter(
        self, adapter_name: str
    ) -> None:
        from django.core.exceptions import ImproperlyConfigured

        from config.settings.base import parse_supplier_connections

        with pytest.raises(ImproperlyConfigured):
            parse_supplier_connections(
                {
                    "SUPPLIER_SLOTS": "SHOPB",
                    "SUPPLIER_SLOT_SHOPB_KEY": "shop-b",
                    "SUPPLIER_SLOT_SHOPB_ADAPTER": adapter_name,
                    "SUPPLIER_SLOT_SHOPB_PRODUCTS_URL": "https://vendor.example/v1/products",
                    "SUPPLIER_SLOT_SHOPB_API_KEY": "key-b",
                    "SUPPLIER_SLOT_SHOPB_CATALOG_MODE": "in_stock_only",
                }
            )

        with pytest.raises(SupplierAdapterError) as exc:
            get_adapter(adapter_name).fetch_catalog(
                _conn(adapter=adapter_name, catalog_mode="in_stock_only"),
                fetcher=lambda **kw: UpstreamResponse(status=200, body=b"{}"),
                deadline=time.monotonic() + 10.0,
            )
        assert exc.value.code == "invalid_config"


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
            # Page 1 of 1 with a next_cursor (cursor past last page)
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "page": 1,
                    "total_pages": 1,
                    "next_cursor": "c2",
                },
                {
                    "items": [{"id": "b", "name": "B", "price": "2", "currency": "USD"}],
                    "page": 2,
                    "total_pages": 1,
                    "has_more": False,
                },
            ],
            # Missing all required completion metadata
            [{"items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}]}],
            # Conflicting boolean alias keys
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "has_more": False,
                    "hasMore": True,
                }
            ],
            # Conflicting cursor alias keys
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "has_more": True,
                    "next_cursor": "c1",
                    "nextCursor": "c2",
                }
            ],
            # Conflicting total_pages alias keys
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "page": 1,
                    "total_pages": 1,
                    "totalPages": 2,
                }
            ],
            # Continuation cursor when total already reached
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "total": 1,
                    "has_more": True,
                    "next_cursor": "c2",
                }
            ],
            # Out-of-range page number
            [
                {
                    "items": [{"id": "a", "name": "A", "price": "1", "currency": "USD"}],
                    "page": 2,
                    "total_pages": 1,
                    "has_more": False,
                }
            ],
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

    def test_single_shot_adapters_reject_untyped_or_contradictory_pagination_metadata(self) -> None:
        base_buyer: dict[str, Any] = {
            "success": True,
            "lang": "en",
            "walletCurrency": "USD",
            "products": [
                {
                    "productId": "p1",
                    "name": "One",
                    "description": "d",
                    "productType": "account",
                    "price": {"amount": "5", "currency": "USD"},
                    "availability": {"available": 1, "sold": 0},
                    "promotions": [],
                    "purchaseRequirements": {},
                }
            ],
        }
        base_dual: dict[str, Any] = {
            "shop": "s",
            "agent": False,
            "products": [
                {
                    "id": "p1",
                    "categoryId": None,
                    "categoryName": "",
                    "name": "One",
                    "kind": "account",
                    "priceBotVnd": "100000",
                    "priceCtvVnd": "0",
                    "priceUsdtCents": "500",
                    "quantityPrices": [],
                    "stock": 1,
                    "sold": 0,
                    "warrantyDays": 0,
                    "visible": True,
                    "description": "",
                }
            ],
        }
        bad_cases: list[tuple[dict[str, Any], str]] = [
            ({"total": "20"}, "invalid_payload"),
            ({"total": 0}, "incomplete_feed"),
            ({"total": 2}, "incomplete_feed"),
            ({"hasMore": "true"}, "invalid_payload"),
            ({"has_more": "false"}, "invalid_payload"),
            ({"hasMore": True}, "incomplete_feed"),
            ({"totalPages": 0}, "incomplete_feed"),
            ({"totalPages": 2}, "incomplete_feed"),
            ({"totalPages": "1"}, "invalid_payload"),
            ({"page": 2}, "incomplete_feed"),
            ({"nextCursor": 123}, "invalid_payload"),
            ({"nextCursor": "c2"}, "incomplete_feed"),
            ({"next_page": "2"}, "invalid_payload"),
            ({"pagination": {"total": 20}}, "incomplete_feed"),
            ({"meta": {"hasMore": "true"}}, "invalid_payload"),
        ]
        for parser, template in (
            (parse_buyer_envelope_products, base_buyer),
            (parse_dual_currency_products, base_dual),
        ):
            for extra, expected_code in bad_cases:
                payload = {**template, **extra}
                with pytest.raises(SupplierAdapterError) as exc:
                    parser(json.dumps(payload).encode())
                assert exc.value.code == expected_code, (extra, exc.value.code)
            consistent = {
                **template,
                "total": 1,
                "totalPages": 1,
                "page": 1,
                "hasMore": False,
                "nextCursor": None,
            }
            res = parser(json.dumps(consistent).encode())
            assert res.is_complete is True
            assert len(res.items) == 1

    def test_cross_slot_secret_in_pagination_cursor_stops_before_next_request(self) -> None:
        other_secret = "Shop-Beta/Secret 99"  # noqa: S105
        encoded_cursors = [
            f"cur-{other_secret}",
            "cur-Shop-Beta%2fSecret%2099",  # lowercase hex
            "".join(f"%{ord(ch):02x}" for ch in other_secret),  # fully percent-encoded lowercase
            "%2553%2568%256f%2570-Beta%252fSecret+99",  # nested mixed-case + plus space
            "Shop-Beta%252fSecret%252b99",  # nested encoded '+'
        ]
        for cursor_val in encoded_cursors:
            calls = 0

            def fake_fetch(_c: str = cursor_val, **_kwargs: Any) -> UpstreamResponse:
                nonlocal calls
                calls += 1
                body = json.dumps(
                    {
                        "items": [self._page_item(1)],
                        "has_more": True,
                        "next_cursor": _c,
                    }
                ).encode()
                return UpstreamResponse(status=200, body=body)

            with pytest.raises(SupplierAdapterError) as exc:
                get_adapter("paginated_catalog_v1").fetch_catalog(
                    _conn(api_key="shop-a-key"),
                    fetcher=fake_fetch,
                    deadline=time.monotonic() + 30.0,
                    all_secrets=(other_secret,),
                )
            assert exc.value.code == "secret_echoed", cursor_val
            assert calls == 1

        # An ordinary percent-encoded cursor containing no configured secret succeeds normally.
        ordinary_pages = [
            {"items": [self._page_item(1)], "next_cursor": "page%3D2%26offset%3D50"},
            {"items": [self._page_item(2)], "next_cursor": None},
        ]
        seen_q: list[Any] = []

        def ok_fetch(**kwargs: Any) -> UpstreamResponse:
            seen_q.append(kwargs.get("query_params"))
            idx = 0 if kwargs.get("query_params") is None else 1
            return UpstreamResponse(status=200, body=json.dumps(ordinary_pages[idx]).encode())

        ok_res = get_adapter("paginated_catalog_v1").fetch_catalog(
            _conn(api_key="shop-a-key"),
            fetcher=ok_fetch,
            deadline=time.monotonic() + 30.0,
            all_secrets=(other_secret,),
        )
        assert ok_res.is_complete is True
        assert ok_res.pages_fetched == 2
        assert seen_q == [None, {"cursor": "page%3D2%26offset%3D50"}]

    def test_cursor_only_terminal_null_succeeds_while_omitted_or_conflicting_cursor_fails(
        self,
    ) -> None:
        # 1. Positive cursor-only protocol: next_cursor on page 1, explicit null on page 2.
        valid_pages = [
            {"items": [self._page_item(1)], "next_cursor": "cur-page-2"},
            {"items": [self._page_item(2)], "next_cursor": None},
        ]

        def fetch_valid(**kwargs: Any) -> UpstreamResponse:
            idx = 0 if kwargs.get("query_params") is None else 1
            return UpstreamResponse(status=200, body=json.dumps(valid_pages[idx]).encode())

        res = get_adapter("paginated_catalog_v1").fetch_catalog(
            _conn(), fetcher=fetch_valid, deadline=time.monotonic() + 30.0
        )
        assert res.is_complete is True
        assert [it.product_id for it in res.items] == ["prod-1", "prod-2"]

        # 2. Omitting next_cursor on page 2 (absent key, not explicit null) must fail closed.
        missing_key_pages = [
            {"items": [self._page_item(1)], "next_cursor": "cur-page-2"},
            {"items": [self._page_item(2)]},
        ]

        def fetch_missing(**kwargs: Any) -> UpstreamResponse:
            idx = 0 if kwargs.get("query_params") is None else 1
            return UpstreamResponse(status=200, body=json.dumps(missing_key_pages[idx]).encode())

        with pytest.raises(SupplierAdapterError) as exc_missing:
            get_adapter("paginated_catalog_v1").fetch_catalog(
                _conn(), fetcher=fetch_missing, deadline=time.monotonic() + 30.0
            )
        assert exc_missing.value.code == "incomplete_feed"

        # 3. Single page with only next_cursor=None (no prior cursor continuation or other proof) fails.
        with pytest.raises(SupplierAdapterError) as exc_single:
            get_adapter("paginated_catalog_v1").fetch_catalog(
                _conn(),
                fetcher=lambda **kw: UpstreamResponse(
                    status=200,
                    body=json.dumps({"items": [self._page_item(1)], "next_cursor": None}).encode(),
                ),
                deadline=time.monotonic() + 30.0,
            )
        assert exc_single.value.code == "incomplete_feed"

        # 4. Explicit null conflicting with total or total_pages fails closed.
        for bad_page2 in (
            {"items": [self._page_item(2)], "next_cursor": None, "total": 5},
            {"items": [self._page_item(2)], "next_cursor": None, "total_pages": 3},
            {"items": [self._page_item(2)], "next_cursor": None, "nextCursor": "c3"},
        ):
            conflict_pages = [
                {"items": [self._page_item(1)], "next_cursor": "cur-page-2"},
                bad_page2,
            ]

            def fetch_conflict(
                _pages: list[dict[str, Any]] = conflict_pages, **kwargs: Any
            ) -> UpstreamResponse:
                idx = 0 if kwargs.get("query_params") is None else 1
                return UpstreamResponse(status=200, body=json.dumps(_pages[idx]).encode())

            with pytest.raises(SupplierAdapterError) as exc_conflict:
                get_adapter("paginated_catalog_v1").fetch_catalog(
                    _conn(), fetcher=fetch_conflict, deadline=time.monotonic() + 30.0
                )
            assert exc_conflict.value.code == "incomplete_feed"


def test_public_adapter_names_and_example_env_stay_strictly_generic() -> None:
    """Adapter registry names stay wire-format generic and `.env.example` stays synthetic."""
    import re

    assert set(ADAPTER_REGISTRY.keys()) == {
        "buyer_envelope_v2",
        "dual_currency_v1",
        "paginated_catalog_v1",
    }
    generic_re = re.compile(r"^[a-z0-9_]+_v[0-9]+$")
    for name in ADAPTER_REGISTRY:
        assert generic_re.fullmatch(name), f"adapter name {name!r} is not wire-format generic"

    root = Path(settings.BASE_DIR)
    env_example = (root / ".env.example").read_text(encoding="utf-8")
    for line in env_example.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, val = stripped.partition("=")
        if key.startswith("SUPPLIER_") and val.strip():
            # Every example supplier URL must use a reserved RFC 2606 `.example` domain.
            if key.endswith("_URL"):
                assert ".example/" in val, f"non-example URL in .env.example: {key}"
