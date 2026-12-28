"""Transport hardening, generic wire-format adapters, pagination completion proofs,
contradictory-signal rejection, and public-repo privacy checks."""

from __future__ import annotations

import json
import time
import tracemalloc
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings

from apps.catalog.supplier_adapters import (
    ADAPTER_REGISTRY,
    MAX_PAGES,
    NormalizedSupplierItem,
    SupplierAdapterError,
    SupplierConnection,
    UpstreamResponse,
    get_adapter,
    parse_buyer_envelope_balance,
    parse_buyer_envelope_products,
    parse_dual_currency_products,
    parse_dual_currency_wallet,
    verify_items_json_safe,
)
from apps.catalog.supplier_adapters.base import string_contains_secret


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
            lambda p: p.pop("agent"),
            lambda p: p["products"][0].pop("priceBotVnd"),
            lambda p: p["products"][0].pop("priceCtvVnd"),
            lambda p: p["products"][0].pop("priceUsdtCents"),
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

    def test_single_shot_adapters_reject_unclear_or_contradictory_pagination_metadata(self) -> None:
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
            ({"total": "20"}, "incomplete_feed"),
            ({"total": "many"}, "invalid_payload"),
            ({"total": 0}, "incomplete_feed"),
            ({"total": 2}, "incomplete_feed"),
            ({"hasMore": "true"}, "incomplete_feed"),
            ({"has_more": "maybe"}, "invalid_payload"),
            ({"hasMore": True}, "incomplete_feed"),
            ({"totalPages": 0}, "incomplete_feed"),
            ({"totalPages": 2}, "incomplete_feed"),
            ({"totalPages": "one"}, "invalid_payload"),
            ({"page": 2}, "incomplete_feed"),
            ({"nextCursor": 123}, "invalid_payload"),
            ({"nextCursor": "c2"}, "incomplete_feed"),
            ({"next_page": "2"}, "incomplete_feed"),
            ({"pagination": {"total": 20}}, "incomplete_feed"),
            ({"meta": {"hasMore": "true"}}, "incomplete_feed"),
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
            # The same facts sent as text say the same.
            as_text = {"total": "1", "totalPages": "1", "page": "1", "hasMore": "false"}
            for paging in (consistent, {**template, **as_text}):
                res = parser(json.dumps(paging).encode())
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
        "flat_catalog_v1",
        "paginated_catalog_v1",
        "parent_detail_v1",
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


class TestHmacSigningAndExtendedSlotConfig:
    def test_hmac_sha256_canonical_signature_matches_exact_test_vectors(self) -> None:
        from apps.catalog._supplier_fetch import sign_hmac_sha256_request

        secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"  # noqa: S105
        get_sig = sign_hmac_sha256_request(
            method="GET",
            request_target="/api/v1/products?limit=50&offset=0",
            timestamp="1793030000",
            nonce="a1b2c3d4e5f60718293a4b5c6d7e8f90",
            body=b"",
            api_secret=secret,
        )
        assert get_sig == "6a72bf3324636024348aac5a95f8851fd010496bd94ef019649751865e298917"

        post_body = (
            b'{"product_id":12,"quantity":2,"request_id":"3f6c1a2e-9b7d-4c1e-8f2a-5d4b3c2a1e0f"}'
        )
        post_sig = sign_hmac_sha256_request(
            method="POST",
            request_target="/api/v1/orders",
            timestamp="1793030000",
            nonce="7c1f0e9a2b3d4c5e6f708192a3b4c5d6",
            body=post_body,
            api_secret=secret,
        )
        assert post_sig == "f462f5d8159de37f118aef880df1fff175222c8e2d123ed01a22f4dc1908606a"

    def test_slot_parser_validates_hmac_default_currency_and_static_query(self) -> None:
        from django.core.exceptions import ImproperlyConfigured

        from config.settings.base import parse_supplier_connections

        base_env = {
            "SUPPLIER_SLOTS": "SIGNED,FLAT",
            "SUPPLIER_SLOT_SIGNED_KEY": "signed-shop",
            "SUPPLIER_SLOT_SIGNED_ADAPTER": "paginated_catalog_v1",
            "SUPPLIER_SLOT_SIGNED_PRODUCTS_URL": "https://signed.example/api/v1/products",
            "SUPPLIER_SLOT_SIGNED_BALANCE_URL": "https://signed.example/api/v1/wallet/balance",
            "SUPPLIER_SLOT_SIGNED_API_KEY": "rsk_example_key",
            "SUPPLIER_SLOT_SIGNED_API_SECRET": "a" * 64,
            "SUPPLIER_SLOT_SIGNED_AUTH_SCHEME": "hmac_sha256",
            "SUPPLIER_SLOT_SIGNED_AUTH_HEADER": "X-Api-Key",
            "SUPPLIER_SLOT_SIGNED_QUERY": "limit=100&include_note=true",
            "SUPPLIER_SLOT_FLAT_KEY": "flat-shop",
            "SUPPLIER_SLOT_FLAT_ADAPTER": "flat_catalog_v1",
            "SUPPLIER_SLOT_FLAT_PRODUCTS_URL": "https://flat.example/v1/products",
            "SUPPLIER_SLOT_FLAT_API_KEY": "flat-key",
            "SUPPLIER_SLOT_FLAT_DEFAULT_CURRENCY": "vnd",
            "SUPPLIER_SLOT_FLAT_CATALOG_MODE": "in_stock_only",
        }
        parsed = parse_supplier_connections(base_env)
        assert parsed["signed-shop"]["auth_scheme"] == "hmac_sha256"
        assert parsed["signed-shop"]["api_secret"] == "a" * 64
        assert parsed["signed-shop"]["static_query"] == "limit=100&include_note=true"
        assert parsed["flat-shop"]["default_currency"] == "VND"
        assert parsed["flat-shop"]["catalog_mode"] == "in_stock_only"

        # HMAC without API_SECRET must fail.
        missing_secret = dict(base_env)
        del missing_secret["SUPPLIER_SLOT_SIGNED_API_SECRET"]
        with pytest.raises(ImproperlyConfigured):
            parse_supplier_connections(missing_secret)

        # Stray API_SECRET on non-HMAC scheme must fail.
        stray_secret = {**base_env, "SUPPLIER_SLOT_FLAT_API_SECRET": "unused-value"}
        with pytest.raises(ImproperlyConfigured):
            parse_supplier_connections(stray_secret)

        # Disallowed or secret-bearing QUERY param must fail.
        for bad_q in ("api_key=leak", "evil=1", "lang=en&lang=ru", "lang=rsk_example_key"):
            bad_env = dict(base_env, SUPPLIER_SLOT_SIGNED_QUERY=bad_q)
            with pytest.raises(ImproperlyConfigured):
                parse_supplier_connections(bad_env)

    def test_hmac_api_secret_is_scrubbed_from_upstream_responses(self) -> None:
        conn = SupplierConnection(
            profile_key="signed-shop",
            adapter="flat_catalog_v1",
            products_url="https://signed.example/v1/products",
            balance_url="",
            api_key="rsk_key_value",
            api_secret="super_secret_hmac_signing_key_64",  # noqa: S106
            auth_header="X-Api-Key",
            auth_scheme="hmac_sha256",
            catalog_mode="full",
        )
        body = json.dumps(
            {
                "products": [
                    {
                        "id": 1,
                        "name": "Plan A",
                        "description": "Echoed super_secret_hmac_signing_key_64",
                        "price": "5.00",
                        "currency": "USD",
                        "stock": 4,
                    }
                ]
            }
        ).encode()
        with pytest.raises(SupplierAdapterError) as exc:
            get_adapter("flat_catalog_v1").fetch_catalog(
                conn,
                fetcher=lambda **kw: UpstreamResponse(status=200, body=body),
                deadline=time.monotonic() + 30.0,
            )
        assert exc.value.code == "secret_echoed"


def _peak_megabytes(work: Callable[[], Any]) -> float:
    tracemalloc.start()
    try:
        work()
        return tracemalloc.get_traced_memory()[1] / 2**20
    finally:
        tracemalloc.stop()


def test_looking_for_our_key_in_a_list_takes_little_memory() -> None:
    """Beside the few megabytes the list itself takes, on a small server."""
    codes = "+%2B+%252B+%25252B+%2525252B+%252525252B %F0%9F%98%80"
    text = "a" * 1_000_000 + codes
    assert _peak_megabytes(lambda: string_contains_secret(text, ("our key",))) < 30
    offer = NormalizedSupplierItem(
        product_id="1",
        source_index=0,
        name="Plan",
        description="a" * 19_900 + codes,
        product_type="account",
        price_amount="5",
        price_currency="USD",
        stock_status="in_stock",
        available=3,
        sold=0,
    )
    assert _peak_megabytes(lambda: verify_items_json_safe([offer] * 50, ("our key",))) < 30


@pytest.mark.parametrize("written", ["our+key/1", "our key/1", "our%2Bkey%2F1", "our+key%25252F1"])
def test_our_key_is_found_however_an_address_writes_it(written: str) -> None:
    assert string_contains_secret(f"see {written} here", ("our+key/1",))
    assert string_contains_secret(f"see {written} here", ("our key/1",))
    assert not string_contains_secret(f"see {written} here", ("our key/2",))


class TestFlatCatalogV1Adapter:
    def test_reads_base_price_when_no_more_specific_price_is_present(self) -> None:
        payload = {
            "products": [
                {"product_id": 10, "name": "Example", "base_price": "4.25", "stock_count": 2},
                {
                    "product_id": 11,
                    "name": "Example Pro",
                    "base_price": "5",
                    "price": "4",
                    "stock_count": 0,
                },
            ]
        }
        result = get_adapter("flat_catalog_v1").fetch_catalog(
            _conn(adapter="flat_catalog_v1"),
            fetcher=lambda **kw: UpstreamResponse(status=200, body=json.dumps(payload).encode()),
            deadline=time.monotonic() + 30.0,
        )
        assert result.is_complete
        assert [(item.product_id, item.price_amount, item.available) for item in result.items] == [
            ("10", "4.25", 2),
            ("11", "4", 0),
        ]

    def test_normalizes_envelopes_bare_lists_markup_dual_currency_and_skips_api_test(self) -> None:
        payload = {
            "count": 3,
            "products": [
                {
                    "id": 10,
                    "name": "<b>Pro Plan</b> 1M",
                    "description": "<blockquote><tg-emoji emoji-id='1'>[OK]</tg-emoji> Fast</blockquote>",
                    "your_price_usdt": 8.36,
                    "your_price": 209000,
                    "currency": {"usdt": "USDT", "vnd": "VND"},
                    "stock": 15,
                    "warranty": {"mode": "duration", "value": 1, "unit": "year", "label": "1 year"},
                },
                {
                    "id": 11,
                    "name_en": "Credit Pack $100",
                    "description_en": "Instant delivery",
                    "category": {"id": 2, "name_en": "AI Credits"},
                    "price_usd": 1.5,
                    "stock": 0,
                    "unlimited": True,
                    "warranty_days": 30,
                },
                {
                    "id": 999,
                    "name": "Synthetic Test",
                    "price_usd": 0.01,
                    "stock": 1,
                    "api_test": True,
                },
            ],
        }
        conn = _conn(adapter="flat_catalog_v1")
        res = get_adapter("flat_catalog_v1").fetch_catalog(
            conn,
            fetcher=lambda **kw: UpstreamResponse(status=200, body=json.dumps(payload).encode()),
            deadline=time.monotonic() + 30.0,
        )
        assert res.is_complete is True
        assert [it.product_id for it in res.items] == ["10", "11"]
        first, second = res.items
        assert first.name == "Pro Plan 1M"
        assert "tg-emoji" not in first.description
        assert first.price_amount == "8.36"
        assert first.price_currency == "USDT"
        assert first.secondary_price_amount == "209000"
        assert first.secondary_price_currency == "VND"
        assert first.structured_warranty_days == 365
        assert second.name == "Credit Pack $100"
        assert second.upstream_category == "AI Credits"
        assert second.stock_status == "manual"
        assert second.structured_warranty_days == 30

    def test_handles_product_slug_id_is_unlimited_negative_stock_and_lifetime_duration(
        self,
    ) -> None:
        payload = {
            "data": [
                {
                    "id": 41,
                    "productSlug": "slug-local-41",
                    "name": "Local Offer",
                    "price": 2.0,
                    "currency": "USD",
                    "stock": -1,
                    "is_unlimited": True,
                    "terms": {"duration_days": 9125},
                },
                {
                    "id": 41,
                    "productSlug": "slug-remote-41",
                    "name": "Remote Offer",
                    "price": 3.0,
                    "currency": "USD",
                    "stock": 5,
                },
            ]
        }
        res = get_adapter("flat_catalog_v1").fetch_catalog(
            _conn(adapter="flat_catalog_v1"),
            fetcher=lambda **kw: UpstreamResponse(status=200, body=json.dumps(payload).encode()),
            deadline=time.monotonic() + 30.0,
        )
        assert [it.product_id for it in res.items] == ["slug-local-41", "slug-remote-41"]
        assert res.items[0].stock_status == "manual"
        assert res.items[0].duration_days == 9125

    def test_flat_catalog_rejects_count_mismatch_and_pagination_signals(self) -> None:
        conn = _conn(adapter="flat_catalog_v1")
        item = {"id": "p1", "name": "Plan", "price": "5.00", "currency": "USD", "stock": 1}
        for bad_payload in (
            {"products": [item], "count": 2},
            {"products": [item], "has_more": True},
            {"products": [item], "next_cursor": "c2"},
            {"products": [item], "last_page": 3},
            {"products": [item], "meta": {"total": 5}},
        ):
            with pytest.raises(SupplierAdapterError) as exc:
                get_adapter("flat_catalog_v1").fetch_catalog(
                    conn,
                    fetcher=lambda _p=bad_payload, **kw: UpstreamResponse(
                        status=200, body=json.dumps(_p).encode()
                    ),
                    deadline=time.monotonic() + 30.0,
                )
            assert exc.value.code == "incomplete_feed"

    def test_flat_catalog_supports_in_stock_only_empty_and_rich_balance_shapes(self) -> None:
        conn = _conn(
            adapter="flat_catalog_v1",
            catalog_mode="in_stock_only",
            balance_url="https://supplier.example/v1/wallet",
        )
        res = get_adapter("flat_catalog_v1").fetch_catalog(
            conn,
            fetcher=lambda **kw: UpstreamResponse(status=200, body=b'{"data":[]}'),
            deadline=time.monotonic() + 30.0,
        )
        assert res.items == []
        assert res.catalog_mode == "in_stock_only"

        for bal_payload, exp_amt, exp_cur, exp_sec in (
            ({"balance_minor": 12550, "currency": "RUB"}, Decimal("125.5"), "RUB", None),
            (
                {"balance_usdt": 12.5, "balance_vnd": 300000},
                Decimal("12.5"),
                "USDT",
                Decimal("300000"),
            ),
            (
                {"data": {"currency": "USD", "available_balance": "4.25"}},
                Decimal("4.25"),
                "USD",
                None,
            ),
            ({"data": {"vnd": 50000, "usd": 2.5}}, Decimal("2.5"), "USD", Decimal("50000")),
            ({"wallet_balance": 7.5}, Decimal("7.5"), "USD", None),
        ):
            bal = get_adapter("flat_catalog_v1").fetch_balance(
                conn,
                fetcher=lambda _b=bal_payload, **kw: UpstreamResponse(
                    status=200, body=json.dumps(_b).encode()
                ),
                deadline=time.monotonic() + 30.0,
            )
            assert bal is not None
            assert bal.amount == exp_amt
            assert bal.currency == exp_cur
            assert bal.secondary_amount == exp_sec


class TestEnhancedPaginatedAndParentDetailAdapters:
    def test_paginated_offset_with_total_variant_id_and_nested_terms(self) -> None:
        pages = {
            0: {
                "ok": True,
                "total": 3,
                "limit": 2,
                "offset": 0,
                "items": [
                    {
                        "variant_id": 101,
                        "product_id": 10,
                        "title": "Plan A",
                        "category_title": "ChatGPT",
                        "price": 31500,
                        "price_rub": 315.0,
                        "price_usdt": 3.78,
                        "in_stock": 0,
                        "available": False,
                        "terms": {
                            "duration_days": 30,
                            "access_type": "account",
                            "warranty": {"type": "full", "minutes": 43200, "text": "30 days"},
                        },
                    },
                    {
                        "variant_id": 102,
                        "product_id": 10,
                        "title": "Plan B",
                        "category_title": "ChatGPT",
                        "price": 60000,
                        "price_rub": 600.0,
                        "price_usdt": 7.2,
                        "in_stock": 9,
                        "available": True,
                    },
                ],
            },
            2: {
                "ok": True,
                "total": 3,
                "limit": 2,
                "offset": 2,
                "items": [
                    {
                        "variant_id": 103,
                        "product_id": 11,
                        "title": "Plan C",
                        "price_usdt": 2.0,
                        "in_stock": 4,
                        "available": True,
                    }
                ],
            },
        }
        seen_q: list[dict[str, str | int] | None] = []
        conn = SupplierConnection(
            profile_key="offset-shop",
            adapter="paginated_catalog_v1",
            products_url="https://offset.example/api/v1/products",
            balance_url="",
            api_key="offset-secret",
            auth_header="Authorization",
            auth_scheme="bearer",
            catalog_mode="full",
            static_query=(("lang", "en"), ("limit", "2")),
        )

        def fetch(**kw: Any) -> UpstreamResponse:
            qp = kw.get("query_params")
            seen_q.append(qp)
            off = int((qp or {}).get("offset", 0))
            return UpstreamResponse(status=200, body=json.dumps(pages[off]).encode())

        res = get_adapter("paginated_catalog_v1").fetch_catalog(
            conn, fetcher=fetch, deadline=time.monotonic() + 30.0
        )
        assert res.is_complete is True
        assert res.pages_fetched == 2
        assert [it.product_id for it in res.items] == ["101", "102", "103"]
        assert res.items[0].stock_status == "out_of_stock"
        assert res.items[0].structured_warranty_minutes == 43200
        assert res.items[1].stock_status == "in_stock"
        assert res.items[1].available == 9
        assert seen_q[0] == {"lang": "en", "limit": "2"}
        assert seen_q[1] == {"lang": "en", "limit": 2, "offset": 2}

    def test_paginated_short_page_bare_list_and_nested_data_items_with_test_skip(self) -> None:
        # 1. Bare list with explicit static limit=2 terminates when page 2 returns < 2 items.
        bare_pages = {
            0: [
                {
                    "variant_id": "v1",
                    "name": "Item 1",
                    "price": 2.0,
                    "stock_count": 5,
                    "note": "N1",
                },
                {
                    "variant_id": "v2",
                    "name": "Item 2",
                    "price": 3.0,
                    "stock_count": 0,
                    "warranty_hours": 48,
                },
            ],
            2: [
                {
                    "variant_id": "v3",
                    "name": "Item 3",
                    "price": 4.0,
                    "stock_count": 1,
                    "infinite_stock": True,
                },
            ],
        }
        conn_bare = SupplierConnection(
            profile_key="bare-shop",
            adapter="paginated_catalog_v1",
            products_url="https://bare.example/v1/products",
            balance_url="",
            api_key="bare-key",
            auth_header="X-API-Key",
            auth_scheme="header",
            catalog_mode="full",
            default_currency="USDT",
            static_query=(("limit", "2"), ("include_note", "true")),
        )
        res_bare = get_adapter("paginated_catalog_v1").fetch_catalog(
            conn_bare,
            fetcher=lambda **kw: UpstreamResponse(
                status=200,
                body=json.dumps(
                    bare_pages[int((kw.get("query_params") or {}).get("offset", 0))]
                ).encode(),
            ),
            deadline=time.monotonic() + 30.0,
        )
        assert [it.product_id for it in res_bare.items] == ["v1", "v2", "v3"]
        assert res_bare.items[0].description == "N1"
        assert res_bare.items[1].structured_warranty_days == 2
        assert res_bare.items[2].stock_status == "manual"

        # 2. Nested data.items with page/pages/total + is_test skip keeps total accounting accurate.
        nested_pages = {
            1: {
                "ok": True,
                "data": {
                    "currency": "USD",
                    "page": 1,
                    "pages": 2,
                    "total": 3,
                    "has_more": True,
                    "items": [
                        {
                            "id": 1,
                            "name": "Real 1",
                            "price": "5.00",
                            "price_kopeks": 41700,
                            "currency": "USD",
                            "stock": 3,
                        },
                        {
                            "id": 99,
                            "name": "API Test",
                            "price": "0.01",
                            "currency": "USD",
                            "stock": None,
                            "is_test": True,
                        },
                    ],
                },
            },
            2: {
                "ok": True,
                "data": {
                    "currency": "USD",
                    "page": 2,
                    "pages": 2,
                    "total": 3,
                    "has_more": False,
                    "items": [
                        {"id": 2, "name": "Real 2", "price": "7.50", "currency": "USD", "stock": 0},
                    ],
                },
            },
        }
        conn_nested = SupplierConnection(
            profile_key="nested-shop",
            adapter="paginated_catalog_v1",
            products_url="https://nested.example/api/v1/products",
            balance_url="",
            api_key="nested-key",
            auth_header="Authorization",
            auth_scheme="bearer",
            catalog_mode="full",
            static_query=(("currency", "USD"), ("limit", "2")),
        )
        res_nested = get_adapter("paginated_catalog_v1").fetch_catalog(
            conn_nested,
            fetcher=lambda **kw: UpstreamResponse(
                status=200,
                body=json.dumps(
                    nested_pages[int((kw.get("query_params") or {}).get("page", 1))]
                ).encode(),
            ),
            deadline=time.monotonic() + 30.0,
        )
        assert [it.product_id for it in res_nested.items] == ["1", "2"]
        assert res_nested.items[0].secondary_price_amount == "417"
        assert res_nested.items[0].secondary_price_currency == "RUB"

    def test_parent_detail_v1_expands_variants_and_fails_closed_on_traversal_or_partial_error(
        self,
    ) -> None:
        conn = SupplierConnection(
            profile_key="detail-shop",
            adapter="parent_detail_v1",
            products_url="https://detail.example/api/v2/products",
            balance_url="https://detail.example/api/v2/wallet/balance",
            api_key="detail-secret",
            auth_header="x-api-key",
            auth_scheme="header",
            catalog_mode="full",
            static_query=(("limit", "100"),),
        )
        list_body = json.dumps(
            {
                "data": [
                    {"id": "prod_1", "title": "Gemini"},
                    {"id": "prod_2", "title": "ChatGPT"},
                ],
                "meta": {"count": 2, "limit": 100, "offset": 0},
            }
        ).encode()
        details = {
            "https://detail.example/api/v2/products/prod_1": {
                "data": {
                    "id": "prod_1",
                    "title": "Gemini",
                    "variants": [
                        {
                            "id": "var_1a",
                            "title": "Gemini Plus 12M",
                            "prices": {"usd": 0.84, "vnd": 21800},
                            "in_stock": True,
                            "available_quantity": 12,
                            "description": "Official invite",
                        }
                    ],
                }
            },
            "https://detail.example/api/v2/products/prod_2": {
                "data": {
                    "id": "prod_2",
                    "title": "ChatGPT",
                    "variants": [
                        {
                            "id": "var_2a",
                            "title": "ChatGPT Plus 1M",
                            "prices": {"usd": 1.74, "vnd": 45000},
                            "in_stock": False,
                            "available_quantity": 0,
                            "description": "Account",
                        }
                    ],
                }
            },
        }

        def fetch_ok(**kw: Any) -> UpstreamResponse:
            url = kw["url"]
            if url == conn.products_url:
                return UpstreamResponse(status=200, body=list_body)
            return UpstreamResponse(status=200, body=json.dumps(details[url]).encode())

        res = get_adapter("parent_detail_v1").fetch_catalog(
            conn, fetcher=fetch_ok, deadline=time.monotonic() + 30.0
        )
        assert [it.product_id for it in res.items] == ["var_1a", "var_2a"]
        assert res.items[0].upstream_category == "Gemini"
        assert res.items[0].price_amount == "0.84"
        assert res.items[0].secondary_price_amount == "21800"
        assert res.items[1].stock_status == "out_of_stock"

        # Path traversal parent ID must fail closed immediately without fetching it.
        bad_list = json.dumps(
            {
                "data": [{"id": "../admin", "title": "Bad"}],
                "meta": {"count": 1, "limit": 100, "offset": 0},
            }
        ).encode()
        with pytest.raises(SupplierAdapterError) as exc_trav:
            get_adapter("parent_detail_v1").fetch_catalog(
                conn,
                fetcher=lambda **kw: UpstreamResponse(status=200, body=bad_list),
                deadline=time.monotonic() + 30.0,
            )
        assert exc_trav.value.code == "invalid_payload"

        # One failing detail call fails the whole refresh so partial data never overwrites good rows.
        def fetch_partial(**kw: Any) -> UpstreamResponse:
            url = kw["url"]
            if url == conn.products_url:
                return UpstreamResponse(status=200, body=list_body)
            if url.endswith("/prod_2"):
                return UpstreamResponse(status=500, error_code="upstream_error")
            return UpstreamResponse(status=200, body=json.dumps(details[url]).encode())

        with pytest.raises(SupplierAdapterError) as exc_part:
            get_adapter("parent_detail_v1").fetch_catalog(
                conn, fetcher=fetch_partial, deadline=time.monotonic() + 30.0
            )
        assert exc_part.value.code == "upstream_error"

    def test_paginated_rejects_contradictory_outer_nested_and_merged_pagination_signals(
        self,
    ) -> None:
        conn = _conn(adapter="paginated_catalog_v1")
        item = {"id": "p1", "name": "Plan 1", "price": "5.00", "currency": "USD", "stock": 4}
        bad_incomplete_payloads: list[dict[str, Any]] = [
            # Outer has_more disagrees with nested data.has_more=false.
            {
                "has_more": True,
                "data": {"items": [item], "has_more": False, "total": 1},
            },
            # Outer total disagrees with inner data.total.
            {
                "total": 5,
                "data": {"items": [item], "has_more": False, "total": 1},
            },
            # pagination.has_more disagrees with meta.has_more (must not overwrite).
            {
                "items": [item],
                "pagination": {"has_more": True},
                "meta": {"has_more": False, "total": 1},
            },
            # Outer meta.total disagrees with inner data.meta.total.
            {
                "meta": {"total": 4},
                "data": {"items": [item], "meta": {"total": 1, "has_more": False}},
            },
            # Outer next_cursor present while inner data claims completion.
            {
                "next_cursor": "cursor-2",
                "data": {"items": [item], "has_more": False, "total": 1},
            },
            # Unsupported next_url continuation signal present.
            {
                "items": [item],
                "has_more": False,
                "total": 1,
                "next_url": "https://supplier.example/v1/products?page=2",
            },
            # Nested variants list carries continuation signal.
            {
                "items": [
                    {
                        "id": "parent-1",
                        "title": "Group A",
                        "has_more": True,
                        "variants": [item],
                    }
                ],
                "has_more": False,
                "total": 1,
            },
            # Nested variants_count disagrees with returned variants length.
            {
                "items": [
                    {
                        "id": "parent-1",
                        "title": "Group A",
                        "variants_count": 3,
                        "variants": [item],
                    }
                ],
                "has_more": False,
                "total": 1,
            },
        ]
        for payload in bad_incomplete_payloads:
            with pytest.raises(SupplierAdapterError) as exc:
                get_adapter("paginated_catalog_v1").fetch_catalog(
                    conn,
                    fetcher=lambda _p=payload, **kw: UpstreamResponse(
                        status=200, body=json.dumps(_p).encode()
                    ),
                    deadline=time.monotonic() + 30.0,
                )
            assert exc.value.code == "incomplete_feed"

        # Non-list variants wrapper must fail closed instead of falling back to parent parsing.
        bad_variants_wrapper = {
            "items": [
                {
                    "id": "parent-1",
                    "name": "Group A",
                    "price": "5.00",
                    "currency": "USD",
                    "stock": 2,
                    "variants": {"items": [item], "has_more": True},
                }
            ],
            "has_more": False,
            "total": 1,
        }
        with pytest.raises(SupplierAdapterError) as exc_wrap:
            get_adapter("paginated_catalog_v1").fetch_catalog(
                conn,
                fetcher=lambda **kw: UpstreamResponse(
                    status=200, body=json.dumps(bad_variants_wrapper).encode()
                ),
                deadline=time.monotonic() + 30.0,
            )
        assert exc_wrap.value.code == "invalid_payload"

        # Matching outer and inner metadata succeeds cleanly.
        valid_nested = {
            "has_more": False,
            "total": 1,
            "data": {"items": [item], "has_more": False, "total": 1},
        }
        res = get_adapter("paginated_catalog_v1").fetch_catalog(
            conn,
            fetcher=lambda **kw: UpstreamResponse(
                status=200, body=json.dumps(valid_nested).encode()
            ),
            deadline=time.monotonic() + 30.0,
        )
        assert res.is_complete is True
        assert [it.product_id for it in res.items] == ["p1"]

    def test_nested_variant_pagination_rejected_and_bare_sku_empty_variants_preserved(
        self,
    ) -> None:
        variant = {"id": "v1", "name": "Variant 1", "price": "5.00", "currency": "USD", "stock": 4}
        bad_groups: list[dict[str, Any]] = [
            {
                "id": "parent-1",
                "title": "Group A",
                "variants": [variant],
                "pagination": {"total": 2},
            },
            {
                "id": "parent-1",
                "title": "Group A",
                "variants": [variant],
                "meta": {"total_count": 2},
            },
            {
                "id": "parent-1",
                "title": "Group A",
                "plans": [variant],
                "pagination": {"page": 2, "total": 1},
            },
            {
                "id": "parent-1",
                "title": "Group A",
                "variants_count": 1,
                "pagination": {"total": 2},
                "variants": [variant],
            },
            {
                "id": "parent-1",
                "title": "Group A",
                "variants": [],
                "pagination": {"total": 2},
            },
        ]
        for adapter_name in ("flat_catalog_v1", "paginated_catalog_v1"):
            conn = _conn(adapter=adapter_name)
            for group in bad_groups:
                payload: dict[str, Any] = (
                    {"products": [group]}
                    if adapter_name == "flat_catalog_v1"
                    else {"items": [group], "has_more": False, "total": 1}
                )
                with pytest.raises(SupplierAdapterError) as exc:
                    get_adapter(adapter_name).fetch_catalog(
                        conn,
                        fetcher=lambda _p=payload, **kw: UpstreamResponse(
                            status=200, body=json.dumps(_p).encode()
                        ),
                        deadline=time.monotonic() + 30.0,
                    )
                assert exc.value.code == "incomplete_feed"

            # Valid bare SKU with optional empty `variants: []` remains a standalone offer.
            bare_sku = {
                "id": "sku-bare",
                "name": "Bare SKU",
                "price": "7.50",
                "currency": "USD",
                "stock": 3,
                "variants": [],
            }
            empty_parent = {
                "id": "empty-group",
                "title": "Empty Parent",
                "variants": [],
            }
            valid_payload: dict[str, Any] = (
                {"products": [bare_sku, empty_parent]}
                if adapter_name == "flat_catalog_v1"
                else {"items": [bare_sku, empty_parent], "has_more": False, "total": 2}
            )
            res = get_adapter(adapter_name).fetch_catalog(
                conn,
                fetcher=lambda _p=valid_payload, **kw: UpstreamResponse(
                    status=200, body=json.dumps(_p).encode()
                ),
                deadline=time.monotonic() + 30.0,
            )
            assert res.is_complete is True
            assert [it.product_id for it in res.items] == ["sku-bare"]
            assert res.items[0].price_amount == "7.5"

    def test_single_shot_lists_reject_positive_offset_and_noninitial_static_pagination(
        self,
    ) -> None:
        item = {"id": "p2", "name": "Second Item", "price": "5.00", "currency": "USD", "stock": 3}

        # 1. Flat catalog rejects positive offset / skip in outer or nested pagination metadata.
        flat_conn = _conn(adapter="flat_catalog_v1")
        for bad_flat in (
            {"products": [item], "pagination": {"offset": 1, "has_more": False}},
            {"products": [item], "offset": 1, "has_more": False},
            {"products": [item], "meta": {"skip": 2, "has_more": False}},
            {"products": [item], "pagination": {"offset": 0}, "meta": {"offset": 1}},
        ):
            with pytest.raises(SupplierAdapterError) as exc:
                get_adapter("flat_catalog_v1").fetch_catalog(
                    flat_conn,
                    fetcher=lambda _p=bad_flat, **kw: UpstreamResponse(
                        status=200, body=json.dumps(_p).encode()
                    ),
                    deadline=time.monotonic() + 30.0,
                )
            assert exc.value.code == "incomplete_feed"

        # 2. Paginated feed rejects positive offset on a nested variant/plan list.
        pag_conn = _conn(adapter="paginated_catalog_v1")
        for bad_nested in (
            {
                "items": [
                    {
                        "id": "parent-1",
                        "title": "Group A",
                        "variants": [item],
                        "pagination": {"offset": 1, "has_more": False},
                    }
                ],
                "has_more": False,
                "total": 1,
            },
            {
                "items": [
                    {
                        "id": "parent-1",
                        "title": "Group A",
                        "plans": [item],
                        "meta": {"skip": 1},
                    }
                ],
                "has_more": False,
                "total": 1,
            },
        ):
            with pytest.raises(SupplierAdapterError) as exc:
                get_adapter("paginated_catalog_v1").fetch_catalog(
                    pag_conn,
                    fetcher=lambda _p=bad_nested, **kw: UpstreamResponse(
                        status=200, body=json.dumps(_p).encode()
                    ),
                    deadline=time.monotonic() + 30.0,
                )
            assert exc.value.code == "incomplete_feed"

        # 3. Valid zero-offset responses succeed on both flat and paginated nested lists.
        valid_flat = {"products": [item], "pagination": {"offset": 0, "has_more": False}}
        res_flat = get_adapter("flat_catalog_v1").fetch_catalog(
            SupplierConnection(
                profile_key="flat-zero",
                adapter="flat_catalog_v1",
                products_url="https://supplier.example/v1/products",
                balance_url="",
                api_key="flat-secret",
                auth_header="X-API-Key",
                static_query=(("offset", "0"), ("page", "1")),
            ),
            fetcher=lambda **kw: UpstreamResponse(status=200, body=json.dumps(valid_flat).encode()),
            deadline=time.monotonic() + 30.0,
        )
        assert res_flat.is_complete is True
        assert [it.product_id for it in res_flat.items] == ["p2"]

        valid_nested = {
            "items": [
                {
                    "id": "parent-1",
                    "title": "Group A",
                    "variants": [item],
                    "pagination": {"offset": 0, "has_more": False},
                }
            ],
            "has_more": False,
            "total": 1,
        }
        res_pag = get_adapter("paginated_catalog_v1").fetch_catalog(
            pag_conn,
            fetcher=lambda **kw: UpstreamResponse(
                status=200, body=json.dumps(valid_nested).encode()
            ),
            deadline=time.monotonic() + 30.0,
        )
        assert res_pag.is_complete is True
        assert [it.product_id for it in res_pag.items] == ["p2"]

        # 4. Flat adapter rejects noninitial static pagination config before fetching.
        bad_flat_conns = [
            SupplierConnection(
                profile_key="flat-bad-offset",
                adapter="flat_catalog_v1",
                products_url="https://supplier.example/v1/products",
                balance_url="",
                api_key="flat-secret",
                auth_header="X-API-Key",
                static_query=(("offset", "1"),),
            ),
            SupplierConnection(
                profile_key="flat-bad-page",
                adapter="flat_catalog_v1",
                products_url="https://supplier.example/v1/products",
                balance_url="",
                api_key="flat-secret",
                auth_header="X-API-Key",
                static_query=(("page", "2"),),
            ),
            SupplierConnection(
                profile_key="flat-bad-cursor",
                adapter="flat_catalog_v1",
                products_url="https://supplier.example/v1/products",
                balance_url="",
                api_key="flat-secret",
                auth_header="X-API-Key",
                static_query=(("cursor", "tok-2"),),
            ),
            SupplierConnection(
                profile_key="flat-bad-url-offset",
                adapter="flat_catalog_v1",
                products_url="https://supplier.example/v1/products?offset=2",
                balance_url="",
                api_key="flat-secret",
                auth_header="X-API-Key",
            ),
        ]
        for bad_conn in bad_flat_conns:
            called = False

            def _should_not_fetch(**_kw: Any) -> UpstreamResponse:
                nonlocal called
                called = True
                return UpstreamResponse(status=200, body=b"[]")

            with pytest.raises(SupplierAdapterError) as exc_cfg:
                get_adapter("flat_catalog_v1").fetch_catalog(
                    bad_conn,
                    fetcher=_should_not_fetch,
                    deadline=time.monotonic() + 30.0,
                )
            assert exc_cfg.value.code == "invalid_config"
            assert called is False

    def test_parent_detail_rejects_contradictory_list_and_detail_pagination_signals(
        self,
    ) -> None:
        conn = SupplierConnection(
            profile_key="detail-shop",
            adapter="parent_detail_v1",
            products_url="https://detail.example/api/v2/products",
            balance_url="",
            api_key="detail-secret",
            auth_header="x-api-key",
            auth_scheme="header",
            catalog_mode="full",
            static_query=(("limit", "100"),),
        )
        valid_detail = {
            "data": {
                "id": "prod_1",
                "title": "Gemini",
                "variants": [
                    {
                        "id": "var_1",
                        "title": "Gemini Plus 12M",
                        "prices": {"usd": 0.84, "vnd": 21800},
                        "in_stock": True,
                        "available_quantity": 5,
                    }
                ],
            }
        }
        bad_parent_lists: list[dict[str, Any]] = [
            # Outer has_more=True contradicts matching meta.count.
            {
                "has_more": True,
                "data": [{"id": "prod_1", "title": "Gemini"}],
                "meta": {"count": 1, "limit": 100, "offset": 0},
            },
            # meta.has_more=True contradicts matching meta.count.
            {
                "data": [{"id": "prod_1", "title": "Gemini"}],
                "meta": {"count": 1, "limit": 100, "offset": 0, "has_more": True},
            },
            # Outer total disagrees with meta.count.
            {
                "total": 4,
                "data": [{"id": "prod_1", "title": "Gemini"}],
                "meta": {"count": 1, "limit": 100, "offset": 0},
            },
            # Outer next_cursor contradicts completion.
            {
                "next_cursor": "page-2",
                "data": [{"id": "prod_1", "title": "Gemini"}],
                "meta": {"count": 1, "limit": 100, "offset": 0},
            },
        ]
        for bad_list in bad_parent_lists:
            with pytest.raises(SupplierAdapterError) as exc:
                get_adapter("parent_detail_v1").fetch_catalog(
                    conn,
                    fetcher=lambda _bl=bad_list, **kw: UpstreamResponse(
                        status=200,
                        body=json.dumps(
                            _bl if kw["url"] == conn.products_url else valid_detail
                        ).encode(),
                    ),
                    deadline=time.monotonic() + 30.0,
                )
            assert exc.value.code == "incomplete_feed"

        valid_list = {
            "data": [{"id": "prod_1", "title": "Gemini"}],
            "meta": {"count": 1, "limit": 100, "offset": 0},
        }
        bad_details: list[dict[str, Any]] = [
            {**valid_detail, "has_more": True},
            {
                "data": {
                    **valid_detail["data"],
                    "has_more": True,
                }
            },
            {
                **valid_detail,
                "meta": {"total": 3},
            },
            {
                "data": {
                    **valid_detail["data"],
                    "variants_count": 3,
                }
            },
            {
                "data": {
                    "id": "prod_1",
                    "title": "Gemini",
                    "variants": [],
                    "has_more": True,
                }
            },
        ]
        for bad_detail in bad_details:
            with pytest.raises(SupplierAdapterError) as exc:
                get_adapter("parent_detail_v1").fetch_catalog(
                    conn,
                    fetcher=lambda _bd=bad_detail, **kw: UpstreamResponse(
                        status=200,
                        body=json.dumps(
                            valid_list if kw["url"] == conn.products_url else _bd
                        ).encode(),
                    ),
                    deadline=time.monotonic() + 30.0,
                )
            assert exc.value.code == "incomplete_feed"

        # Non-list variants in detail response must fail closed.
        non_list_variants = {
            "data": {
                "id": "prod_1",
                "title": "Gemini",
                "price": "1.00",
                "currency": "USD",
                "stock": 1,
                "variants": {"items": valid_detail["data"]["variants"], "has_more": True},
            }
        }
        with pytest.raises(SupplierAdapterError) as exc_bad_var:
            get_adapter("parent_detail_v1").fetch_catalog(
                conn,
                fetcher=lambda **kw: UpstreamResponse(
                    status=200,
                    body=json.dumps(
                        valid_list if kw["url"] == conn.products_url else non_list_variants
                    ).encode(),
                ),
                deadline=time.monotonic() + 30.0,
            )
        assert exc_bad_var.value.code == "invalid_payload"

    def test_parent_detail_enforces_byte_budget_as_responses_arrive_with_bounded_concurrency(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        from apps.catalog.supplier_adapters import parent_detail_v1

        monkeypatch.setattr(parent_detail_v1, "MAX_TOTAL_FEED_BYTES", 12_000)
        monkeypatch.setattr(parent_detail_v1, "DETAIL_FETCH_CONCURRENCY", 2)

        conn = SupplierConnection(
            profile_key="detail-budget",
            adapter="parent_detail_v1",
            products_url="https://detail.example/api/v2/products",
            balance_url="",
            api_key="detail-secret",
            auth_header="x-api-key",
            auth_scheme="header",
            catalog_mode="full",
            static_query=(("limit", "100"),),
        )
        parent_rows = [{"id": f"prod_{i}", "title": f"Group {i}"} for i in range(10)]
        list_body = json.dumps(
            {"data": parent_rows, "meta": {"count": 10, "limit": 100, "offset": 0}}
        ).encode()

        lock = threading.Lock()
        detail_calls = 0
        in_flight = 0
        max_in_flight = 0
        seen_max_bytes: list[int] = []

        def fetch_large(**kw: Any) -> UpstreamResponse:
            nonlocal detail_calls, in_flight, max_in_flight
            url = kw["url"]
            if url == conn.products_url:
                return UpstreamResponse(status=200, body=list_body)
            with lock:
                detail_calls += 1
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                seen_max_bytes.append(int(kw.get("max_bytes") or 0))
            try:
                time.sleep(0.02)
                pid = url.rsplit("/", 1)[-1]
                body = json.dumps(
                    {
                        "data": {
                            "id": pid,
                            "title": pid,
                            "variants": [
                                {
                                    "id": f"var_{pid}",
                                    "title": f"Plan {pid}",
                                    "description": "x" * 4200,
                                    "prices": {"usd": 2.0},
                                    "in_stock": True,
                                    "available_quantity": 3,
                                }
                            ],
                        }
                    }
                ).encode()
                return UpstreamResponse(status=200, body=body)
            finally:
                with lock:
                    in_flight -= 1

        with pytest.raises(SupplierAdapterError) as exc:
            get_adapter("parent_detail_v1").fetch_catalog(
                conn, fetcher=fetch_large, deadline=time.monotonic() + 30.0
            )
        assert exc.value.code == "invalid_payload"
        assert max_in_flight <= 2
        assert detail_calls < 10
        assert all(0 < mb <= 12_000 for mb in seen_max_bytes)

        # Within-budget batch preserves deterministic parent ordering even with out-of-order returns.
        small_rows = [{"id": f"prod_{i}", "title": f"Group {i}"} for i in range(3)]
        small_list = json.dumps(
            {"data": small_rows, "meta": {"count": 3, "limit": 100, "offset": 0}}
        ).encode()

        def fetch_out_of_order(**kw: Any) -> UpstreamResponse:
            url = kw["url"]
            if url == conn.products_url:
                return UpstreamResponse(status=200, body=small_list)
            pid = url.rsplit("/", 1)[-1]
            if pid == "prod_0":
                time.sleep(0.04)
            body = json.dumps(
                {
                    "data": {
                        "id": pid,
                        "title": pid,
                        "variants": [
                            {
                                "id": f"var_{pid}",
                                "title": f"Plan {pid}",
                                "prices": {"usd": 2.0},
                                "in_stock": True,
                                "available_quantity": 2,
                            }
                        ],
                    }
                }
            ).encode()
            return UpstreamResponse(status=200, body=body)

        res = get_adapter("parent_detail_v1").fetch_catalog(
            conn, fetcher=fetch_out_of_order, deadline=time.monotonic() + 30.0
        )
        assert [it.product_id for it in res.items] == ["var_prod_0", "var_prod_1", "var_prod_2"]
        assert [it.source_index for it in res.items] == [0, 1, 2]

    def test_parent_detail_reserves_inflight_bytes_so_combined_reads_never_exceed_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        from apps.catalog.supplier_adapters import parent_detail_v1

        conn = SupplierConnection(
            profile_key="detail-strict-cap",
            adapter="parent_detail_v1",
            products_url="https://detail.example/api/v2/products",
            balance_url="",
            api_key="detail-secret",
            auth_header="x-api-key",
            auth_scheme="header",
            catalog_mode="full",
            static_query=(("limit", "100"),),
        )
        list_body = json.dumps(
            {
                "data": [
                    {"id": "prod_0", "title": "Group 0"},
                    {"id": "prod_1", "title": "Group 1"},
                ],
                "meta": {"count": 2, "limit": 100, "offset": 0},
            }
        ).encode()
        detail_body = json.dumps(
            {
                "data": {
                    "id": "prod_0",
                    "title": "Group 0",
                    "variants": [
                        {
                            "id": "v0",
                            "title": "Plan",
                            "prices": {"usd": 2.0},
                            "in_stock": True,
                            "available_quantity": 1,
                        }
                    ],
                }
            }
        ).encode()
        # Tight budget: enough for list + one detail, far below list + two details.
        budget = len(list_body) + len(detail_body) + 10
        monkeypatch.setattr(parent_detail_v1, "MAX_TOTAL_FEED_BYTES", budget)
        monkeypatch.setattr(parent_detail_v1, "MAX_RESPONSE_BYTES", len(detail_body) + 10)
        monkeypatch.setattr(parent_detail_v1, "DETAIL_FETCH_CONCURRENCY", 2)

        lock = threading.Lock()
        bytes_read = 0

        def bounded_fetch(**kw: Any) -> UpstreamResponse:
            nonlocal bytes_read
            url = kw["url"]
            req_cap = int(kw.get("max_bytes") or 0)
            payload = list_body if url == conn.products_url else detail_body
            if url != conn.products_url:
                time.sleep(0.02)
            # Simulate a real transport that enforces `max_bytes` while reading the stream.
            if len(payload) > req_cap:
                with lock:
                    bytes_read += max(0, req_cap)
                return UpstreamResponse(status=200, error_code="response_too_large")
            with lock:
                bytes_read += len(payload)
            return UpstreamResponse(status=200, body=payload)

        with pytest.raises(SupplierAdapterError) as exc:
            get_adapter("parent_detail_v1").fetch_catalog(
                conn, fetcher=bounded_fetch, deadline=time.monotonic() + 30.0
            )
        assert exc.value.code in {"response_too_large", "invalid_payload"}
        assert bytes_read <= budget

        # With headroom for two full per-response reservations, parallel fetching still runs.
        monkeypatch.setattr(parent_detail_v1, "MAX_TOTAL_FEED_BYTES", 20_000)
        monkeypatch.setattr(parent_detail_v1, "MAX_RESPONSE_BYTES", 5_000)
        in_flight_now = 0
        peak_in_flight = 0

        def parallel_ok_fetch(**kw: Any) -> UpstreamResponse:
            nonlocal in_flight_now, peak_in_flight
            url = kw["url"]
            if url == conn.products_url:
                return UpstreamResponse(status=200, body=list_body)
            pid = url.rsplit("/", 1)[-1]
            with lock:
                in_flight_now += 1
                peak_in_flight = max(peak_in_flight, in_flight_now)
            try:
                time.sleep(0.03)
                body = json.dumps(
                    {
                        "data": {
                            "id": pid,
                            "title": pid,
                            "variants": [
                                {
                                    "id": f"v_{pid}",
                                    "title": f"Plan {pid}",
                                    "prices": {"usd": 2.0},
                                    "in_stock": True,
                                    "available_quantity": 1,
                                }
                            ],
                        }
                    }
                ).encode()
                return UpstreamResponse(status=200, body=body)
            finally:
                with lock:
                    in_flight_now -= 1

        ok_res = get_adapter("parent_detail_v1").fetch_catalog(
            conn, fetcher=parallel_ok_fetch, deadline=time.monotonic() + 30.0
        )
        assert [it.product_id for it in ok_res.items] == ["v_prod_0", "v_prod_1"]
        assert peak_in_flight == 2

    def test_structured_parser_preserves_dual_currency_unavailability_precedence_and_kopeks_fx(
        self,
    ) -> None:
        conn_pag = _conn(adapter="paginated_catalog_v1")

        # 1. Previously supported price_usdt + local price/price_amount/dict preserves secondary.
        dual_payload = {
            "has_more": False,
            "total": 5,
            "items": [
                {
                    "id": "dual-price",
                    "name": "Dual Local Price",
                    "price_usdt": "4.75",
                    "price": "120000",
                    "currency": "VND",
                    "stock": 4,
                },
                {
                    "id": "dual-amount",
                    "name": "Dual Price Amount",
                    "price_usdt": "4.75",
                    "price_amount": "120000",
                    "currency": "VND",
                    "stock": 4,
                },
                {
                    "id": "dual-dict",
                    "name": "Dual Dict Price",
                    "price_usd": "4.75",
                    "price": {"amount": "120000", "currency": "VND"},
                    "stock": 4,
                },
                {
                    "id": "dual-rub-kopeks",
                    "name": "Dual Price RUB Precedence",
                    "price_usdt": 3.78,
                    "price_rub": 315.0,
                    "price": 31500,
                    "in_stock": 5,
                    "available": True,
                },
                {
                    "id": "same-usd",
                    "name": "Same Currency No Duplicate Secondary",
                    "price_usdt": "4.75",
                    "price": "4.75",
                    "currency": "USDT",
                    "stock": 4,
                },
            ],
        }
        res_dual = get_adapter("paginated_catalog_v1").fetch_catalog(
            conn_pag,
            fetcher=lambda **kw: UpstreamResponse(
                status=200, body=json.dumps(dual_payload).encode()
            ),
            deadline=time.monotonic() + 30.0,
        )
        by_id = {it.product_id: it for it in res_dual.items}
        for pid, primary_cur in (
            ("dual-price", "USDT"),
            ("dual-amount", "USDT"),
            ("dual-dict", "USD"),
        ):
            assert by_id[pid].price_amount == "4.75"
            assert by_id[pid].price_currency == primary_cur
            assert by_id[pid].usd_equivalent_price == "4.75"
            assert by_id[pid].secondary_price_amount == "120000"
            assert by_id[pid].secondary_price_currency == "VND"
        assert by_id["dual-rub-kopeks"].secondary_price_amount == "315"
        assert by_id["dual-rub-kopeks"].secondary_price_currency == "RUB"
        assert by_id["same-usd"].secondary_price_amount is None
        assert by_id["same-usd"].secondary_price_currency == ""

        # 2. Explicit unavailability flags override remaining numeric stock and unlimited flags.
        unavail_payload = {
            "has_more": False,
            "total": 6,
            "items": [
                {
                    "id": "avail-false-stock",
                    "name": "Unavailable With Stock",
                    "price": "5.00",
                    "currency": "USD",
                    "available": False,
                    "stock": 5,
                },
                {
                    "id": "instock-false-qty",
                    "name": "InStock False With Qty",
                    "price": "5.00",
                    "currency": "USD",
                    "in_stock": False,
                    "available_quantity": 12,
                },
                {
                    "id": "is-instock-false",
                    "name": "IsInStock False With Count",
                    "price": "5.00",
                    "currency": "USD",
                    "is_in_stock": False,
                    "stock_count": 7,
                },
                {
                    "id": "avail-false-null-stock",
                    "name": "Unavailable With Null Stock",
                    "price": "5.00",
                    "currency": "USD",
                    "available": False,
                    "stock": None,
                },
                {
                    "id": "maint-true",
                    "name": "Under Maintenance",
                    "price_usdt": "5.00",
                    "available": 5,
                    "in_stock": True,
                    "maintenance": True,
                },
                {
                    "id": "truly-in-stock",
                    "name": "Available Offer",
                    "price": "5.00",
                    "currency": "USD",
                    "available": True,
                    "stock": 5,
                    "maintenance": False,
                },
            ],
        }
        res_unavail = get_adapter("paginated_catalog_v1").fetch_catalog(
            conn_pag,
            fetcher=lambda **kw: UpstreamResponse(
                status=200, body=json.dumps(unavail_payload).encode()
            ),
            deadline=time.monotonic() + 30.0,
        )
        u_by_id = {it.product_id: it for it in res_unavail.items}
        for pid in (
            "avail-false-stock",
            "instock-false-qty",
            "is-instock-false",
            "avail-false-null-stock",
            "maint-true",
        ):
            assert u_by_id[pid].stock_status == "out_of_stock"
            assert u_by_id[pid].available == 0
        assert u_by_id["truly-in-stock"].stock_status == "in_stock"
        assert u_by_id["truly-in-stock"].available == 5

        # 3. Kopeks + envelope exchange_rate fallback derives usd_equivalent_price cleanly.
        kopeks_fx_payload = {
            "ok": True,
            "data": {
                "page": 1,
                "pages": 1,
                "total": 3,
                "has_more": False,
                "exchange_rate": {
                    "base": "USD",
                    "quote": "RUB",
                    "rate": "83.49920337002368",
                    "updated_at": "2026-12-20T10:47:31.980Z",
                },
                "items": [
                    {
                        "id": 1,
                        "name": "Kopeks Only With Envelope FX",
                        "price_kopeks": 83500,
                        "settlement_currency": "RUB",
                        "stock": 3,
                        "available": True,
                    },
                    {
                        "id": 2,
                        "name": "Direct USD Plus Kopeks Settlement",
                        "price": "5.00",
                        "currency": "USD",
                        "price_kopeks": 41750,
                        "settlement_currency": "RUB",
                        "stock": 2,
                        "available": True,
                    },
                    {
                        "id": 3,
                        "name": "RUB Major With Envelope FX",
                        "price": "835.00",
                        "currency": "RUB",
                        "price_kopeks": 83500,
                        "settlement_currency": "RUB",
                        "stock": 2,
                        "available": True,
                    },
                ],
            },
        }
        res_fx = get_adapter("paginated_catalog_v1").fetch_catalog(
            conn_pag,
            fetcher=lambda **kw: UpstreamResponse(
                status=200, body=json.dumps(kopeks_fx_payload).encode()
            ),
            deadline=time.monotonic() + 30.0,
        )
        fx_by_id = {it.product_id: it for it in res_fx.items}
        assert fx_by_id["1"].price_amount == "835"
        assert fx_by_id["1"].price_currency == "RUB"
        assert fx_by_id["1"].usd_equivalent_price == "10.0001"
        assert fx_by_id["2"].price_amount == "5"
        assert fx_by_id["2"].price_currency == "USD"
        assert fx_by_id["2"].usd_equivalent_price == "5"
        assert fx_by_id["2"].secondary_price_amount == "417.5"
        assert fx_by_id["2"].secondary_price_currency == "RUB"
        assert fx_by_id["3"].price_amount == "835"
        assert fx_by_id["3"].price_currency == "RUB"
        assert fx_by_id["3"].usd_equivalent_price == "10.0001"

        # Malformed envelope exchange_rate (zero or negative) must fail closed.
        for bad_rate in ("0", "-83.5", "not-a-rate"):
            bad_fx = {
                "has_more": False,
                "total": 1,
                "exchange_rate": {"base": "USD", "quote": "RUB", "rate": bad_rate},
                "items": [
                    {"id": 1, "name": "Bad FX", "price_kopeks": 83500, "stock": 1},
                ],
            }
            with pytest.raises(SupplierAdapterError) as exc_fx:
                get_adapter("paginated_catalog_v1").fetch_catalog(
                    conn_pag,
                    fetcher=lambda _bf=bad_fx, **kw: UpstreamResponse(
                        status=200, body=json.dumps(_bf).encode()
                    ),
                    deadline=time.monotonic() + 30.0,
                )
            assert exc_fx.value.code == "invalid_payload"

    def test_conflicting_currency_defaults_and_fx_overflow_fail_closed(self) -> None:
        item = {"id": "p1", "name": "Local Offer", "price": "120000", "stock": 4}
        for adapter_name in ("paginated_catalog_v1", "flat_catalog_v1"):
            conn = _conn(adapter=adapter_name)
            conflicting = (
                {
                    "currency": "VND",
                    "meta": {"currency": "USD"},
                    "items": [item],
                    "has_more": False,
                    "total": 1,
                }
                if adapter_name == "paginated_catalog_v1"
                else {"currency": "VND", "meta": {"currency": "USD"}, "products": [item]}
            )
            with pytest.raises(SupplierAdapterError) as exc_cur:
                get_adapter(adapter_name).fetch_catalog(
                    conn,
                    fetcher=lambda _p=conflicting, **kw: UpstreamResponse(
                        status=200, body=json.dumps(_p).encode()
                    ),
                    deadline=time.monotonic() + 30.0,
                )
            assert exc_cur.value.code == "invalid_payload"

            agreeing = (
                {
                    "currency": "VND",
                    "meta": {"currency": "VND"},
                    "items": [item],
                    "has_more": False,
                    "total": 1,
                }
                if adapter_name == "paginated_catalog_v1"
                else {"currency": "VND", "meta": {"currency": "VND"}, "products": [item]}
            )
            res = get_adapter(adapter_name).fetch_catalog(
                conn,
                fetcher=lambda _p=agreeing, **kw: UpstreamResponse(
                    status=200, body=json.dumps(_p).encode()
                ),
                deadline=time.monotonic() + 30.0,
            )
            assert res.items[0].price_currency == "VND"
            assert res.items[0].price_amount == "120000"
            assert res.items[0].usd_equivalent_price is None

        # Out-of-range FX conversion must raise SupplierAdapterError, never InvalidOperation.
        conn_pag = _conn(adapter="paginated_catalog_v1")
        overflow_payloads = [
            {
                "has_more": False,
                "total": 1,
                "exchange_rate": {
                    "base": "USD",
                    "quote": "RUB",
                    "rate": "0.000000000000000001",
                },
                "items": [
                    {
                        "id": "fx-div-overflow",
                        "name": "Huge RUB Price",
                        "price": "10000000000",
                        "currency": "RUB",
                        "stock": 1,
                    }
                ],
            },
            {
                "has_more": False,
                "total": 1,
                "exchange_rate": {
                    "base": "RUB",
                    "quote": "USD",
                    "rate": "10000000000",
                },
                "items": [
                    {
                        "id": "fx-mul-overflow",
                        "name": "Huge RUB Mul",
                        "price": "10000000000",
                        "currency": "RUB",
                        "stock": 1,
                    }
                ],
            },
            {
                "has_more": False,
                "total": 1,
                "exchange_rate": {
                    "base": "USD",
                    "quote": "RUB",
                    "rate": "0.000000000000000001",
                },
                "items": [
                    {
                        "id": "fx-kopeks-overflow",
                        "name": "Huge Kopeks",
                        "price_kopeks": 10**12,
                        "settlement_currency": "RUB",
                        "stock": 1,
                    }
                ],
            },
        ]
        for payload in overflow_payloads:
            with pytest.raises(SupplierAdapterError) as exc_ov:
                get_adapter("paginated_catalog_v1").fetch_catalog(
                    conn_pag,
                    fetcher=lambda _p=payload, **kw: UpstreamResponse(
                        status=200, body=json.dumps(_p).encode()
                    ),
                    deadline=time.monotonic() + 30.0,
                )
            assert exc_ov.value.code == "invalid_payload"

    @pytest.mark.parametrize(
        ("currency_map", "expected_secondary"),
        [
            ({"usdt": "$", "vnd": "₫"}, "VND"),
            ({"local": "VND"}, "VND"),
            ({"primary": "USD", "secondary": "RUB"}, "RUB"),
        ],
    )
    def test_flat_catalog_parses_currency_code_and_symbol_maps(
        self, currency_map: dict[str, str], expected_secondary: str
    ) -> None:
        conn = _conn(adapter="flat_catalog_v1")
        payload = {
            "success": True,
            "count": 1,
            "products": [
                {
                    "id": "dual-sym-1",
                    "name": "Example Pro 1 Year",
                    "currency": currency_map,
                    "your_price_usdt": 8.36,
                    "your_price": 209000,
                    "stock": 4,
                    "warranty": {"label": "No warranty", "mode": "none"},
                }
            ],
        }
        result = get_adapter("flat_catalog_v1").fetch_catalog(
            conn,
            fetcher=lambda **kw: UpstreamResponse(status=200, body=json.dumps(payload).encode()),
            deadline=time.monotonic() + 30.0,
        )
        assert result.is_complete is True
        assert len(result.items) == 1
        item = result.items[0]
        assert item.price_currency == "USDT"
        assert item.price_amount == "8.36"
        assert item.secondary_price_currency == expected_secondary
        assert item.secondary_price_amount == "209000"

    def test_flat_catalog_reads_a_price_and_a_balance_written_per_currency(self) -> None:
        """Some lists put the map under `price` and `balance` themselves, with no `amount`."""
        product = {
            "id": "sample-1",
            "name": "Sample key",
            "delivery": "code",
            "warranty": "Full warranty",
            "stock": 396,
            "price": {"IDR": 10100, "USD": 0.55},
            "tiers": [{"min": 1, "price": {"IDR": 10100, "USD": 0.55}}],
        }
        sold_out = {**product, "id": "sample-2", "stock": 0, "price": {"IDR": 18000, "USD": 1}}
        conn = _conn(adapter="flat_catalog_v1", balance_url="https://supplier.example.test/balance")

        def fetcher(*, url: str, **_kwargs: Any) -> UpstreamResponse:
            wallet = {"ok": True, "balance": {"IDR": 90900, "USD": 4.95}}
            catalog = {"ok": True, "products": [product, sold_out]}
            answer = wallet if url == conn.balance_url else catalog
            return UpstreamResponse(status=200, body=json.dumps(answer).encode())

        adapter, deadline = get_adapter("flat_catalog_v1"), time.monotonic() + 30.0
        result = adapter.fetch_catalog(conn, fetcher=fetcher, deadline=deadline)
        first, second = result.items
        assert (first.price_amount, first.price_currency) == ("0.55", "USD")
        assert (first.secondary_price_amount, first.secondary_price_currency) == ("10100", "IDR")
        assert (first.product_type, first.available) == ("code", 396)
        assert (second.price_amount, second.stock_status) == ("1", "out_of_stock")
        balance = adapter.fetch_balance(conn, fetcher=fetcher, deadline=deadline)
        assert balance is not None
        assert (balance.amount, balance.currency) == (Decimal("4.95"), "USD")
