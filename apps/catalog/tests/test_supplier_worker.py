"""Tests for isolated SUPPLIER_HUEY queue, atomic job execution, change history,
reconciliation modes, warranty precedence, unverified offer ranking, and rollback safety."""

from __future__ import annotations

import datetime
import json
import threading
from decimal import Decimal
from typing import Any

import pytest
from django.db import close_old_connections
from django.utils import timezone
from huey.contrib.djhuey import HUEY

from apps.catalog import supplier_admin, supplier_feed
from apps.catalog.models import (
    PlanSupplierLink,
    SupplierItem,
    SupplierItemChange,
    SupplierRefreshJob,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.catalog.supplier_adapters import UpstreamResponse
from apps.catalog.supplier_queue import SUPPLIER_HUEY
from apps.catalog.tests.test_supplier_watch import _make_plan

pytestmark = pytest.mark.django_db


def _envelope(items: list[dict[str, Any]]) -> bytes:
    return json.dumps(
        {"success": True, "lang": "en", "walletCurrency": "USD", "products": items}
    ).encode()


def _prod(
    idx: int,
    *,
    product_id: str | None = None,
    name: str | None = None,
    price: float = 10.0,
    available: int | None = 5,
    sold: int = 1,
    description: str = "Plan details.",
) -> dict[str, Any]:
    return {
        "productId": product_id or f"p-{idx:03d}",
        "name": name or f"ChatGPT Plus Plan {idx:03d} (28D warranty)",
        "description": description,
        "productType": "account",
        "price": {"amount": price, "currency": "USD"},
        "availability": {"available": available, "sold": sold},
        "promotions": [],
        "purchaseRequirements": {},
    }


def _configure_primary(settings: Any) -> None:
    settings.SUPPLIER_CONNECTIONS = {
        "primary": {
            "profile_key": "primary",
            "adapter": "buyer_envelope_v2",
            "products_url": "https://primary.example/v2/products",
            "balance_url": "https://primary.example/v2/balance",
            "api_key": "primary-secret",
            "auth_header": "X-Buyer-Key",
            "auth_scheme": "header",
            "catalog_mode": "full",
        }
    }


class TestSupplierWorkerIsolationAndSafety:
    def test_enqueue_uses_isolated_supplier_queue_not_main_huey(self, settings: Any) -> None:
        _configure_primary(settings)
        job = supplier_feed.enqueue_supplier_refresh("primary")
        assert job.status == SupplierRefreshJob.Status.QUEUED
        assert job.enqueued_at is not None
        assert HUEY.storage.queue_size() == 0
        assert SUPPLIER_HUEY.storage.queue_size() == 1

    def test_redis_enqueue_failure_releases_claim_and_allows_immediate_retry(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)

        def boom(*_args: Any, **_kwargs: Any) -> None:
            raise ConnectionError("redis down")

        monkeypatch.setattr("apps.catalog.supplier_queue.execute_supplier_refresh_job", boom)
        with pytest.raises(supplier_feed.SupplierFeedError) as exc:
            supplier_feed.enqueue_supplier_refresh("primary")
        assert exc.value.code == "queue_unavailable"
        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.refresh_token == ""
        assert snap.refresh_expires_at is None
        assert snap.last_attempted_at is None
        assert SupplierRefreshJob.objects.filter(
            status="failed", error_code="queue_unavailable"
        ).exists()

    def test_duplicate_queue_delivery_triggers_only_one_upstream_fetch(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)
        job = supplier_feed.enqueue_supplier_refresh("primary")
        calls = 0
        calls_lock = threading.Lock()
        entered = threading.Event()
        release = threading.Event()

        def slow_fetch(**kw: Any) -> UpstreamResponse:
            nonlocal calls
            with calls_lock:
                calls += 1
            if "balance" in kw["url"]:
                return UpstreamResponse(
                    status=200,
                    body=json.dumps(
                        {"success": True, "lang": "en", "currency": "USD", "balance": 12.5}
                    ).encode(),
                )
            entered.set()
            release.wait(timeout=5.0)
            return UpstreamResponse(status=200, body=_envelope([_prod(1)]))

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", slow_fetch)
        # First call runs once; second call sees status != QUEUED and skips HTTP completely.
        release.set()
        res1 = supplier_feed.run_supplier_refresh_job(job.pk)
        res2 = supplier_feed.run_supplier_refresh_job(job.pk)
        assert res1 is not None
        assert res2 is None
        assert calls == 2  # 1 products + 1 balance, zero duplicates!
        job.refresh_from_db()
        assert job.status == SupplierRefreshJob.Status.SUCCEEDED

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_duplicate_deliveries_fetch_only_once(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)
        job = supplier_feed.enqueue_supplier_refresh("primary")
        calls = 0
        calls_lock = threading.Lock()
        entered = threading.Event()
        release = threading.Event()

        def slow_fetch(**kw: Any) -> UpstreamResponse:
            nonlocal calls
            if "balance" in kw["url"]:
                return UpstreamResponse(status=500, error_code="upstream_error")
            with calls_lock:
                calls += 1
            entered.set()
            release.wait(timeout=5.0)
            return UpstreamResponse(status=200, body=_envelope([_prod(1)]))

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", slow_fetch)

        def worker() -> None:
            from django.db import connections

            close_old_connections()
            try:
                supplier_feed.run_supplier_refresh_job(job.pk)
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        assert entered.wait(timeout=5.0)
        t2.start()
        t2.join(timeout=5.0)
        release.set()
        t1.join(timeout=5.0)
        assert calls == 1

    def test_stale_drop_confirmation_carried_to_worker_is_rechecked_under_lock(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)
        old_time = timezone.now() - datetime.timedelta(minutes=5)
        snap = SupplierSnapshot.objects.create(
            key="primary",
            item_count=25,
            currency="USD",
            fetched_at=old_time,
            last_error_code="suspicious_drop",
            last_error_at=old_time,
        )
        token = supplier_feed.drop_warning_token(snap)
        job = supplier_feed.enqueue_supplier_refresh("primary", confirm_drop_token=token)
        assert job.confirm_drop_token == token

        # Snapshot changes before worker enters Phase 3.
        SupplierSnapshot.objects.filter(pk=snap.pk).update(
            fetched_at=timezone.now() - datetime.timedelta(seconds=30),
            item_count=25,
        )
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=_envelope([_prod(1), _prod(2)])),
        )
        res = supplier_feed.run_supplier_refresh_job(job.pk)
        assert res is None
        job.refresh_from_db()
        assert job.status == SupplierRefreshJob.Status.FAILED
        assert job.error_code == "stale_drop_confirmation"
        snap.refresh_from_db()
        assert snap.item_count == 25

    def test_reconcile_stalled_jobs_recovers_expired_claims_and_requeues_unpushed(
        self, settings: Any
    ) -> None:
        _configure_primary(settings)
        dead_claim = "dead-claim-id"
        live_claim = "live-claim-id"
        expired_snap = SupplierSnapshot.objects.create(
            key="dead-shop",
            refresh_token=dead_claim,
            refresh_expires_at=timezone.now() - datetime.timedelta(seconds=10),
        )
        dead_job = SupplierRefreshJob.objects.create(
            supplier=expired_snap,
            token=dead_claim,
            status=SupplierRefreshJob.Status.RUNNING,
            queued_at=timezone.now() - datetime.timedelta(minutes=3),
            started_at=timezone.now() - datetime.timedelta(minutes=3),
        )
        live_snap = SupplierSnapshot.objects.create(
            key="unpushed-shop",
            refresh_token=live_claim,
            refresh_expires_at=timezone.now() + datetime.timedelta(seconds=90),
        )
        unpushed_job = SupplierRefreshJob.objects.create(
            supplier=live_snap,
            token=live_claim,
            status=SupplierRefreshJob.Status.QUEUED,
            queued_at=timezone.now() - datetime.timedelta(seconds=20),
            enqueued_at=None,
        )

        recovered = supplier_feed.reconcile_stalled_jobs()
        assert recovered == 2
        dead_job.refresh_from_db()
        expired_snap.refresh_from_db()
        assert dead_job.status == SupplierRefreshJob.Status.FAILED
        assert dead_job.error_code == "worker_interrupted"
        assert expired_snap.refresh_token == ""
        unpushed_job.refresh_from_db()
        assert unpushed_job.enqueued_at is not None
        assert SUPPLIER_HUEY.storage.queue_size() == 1


class TestWarrantyDenialAndStructuredParity:
    @pytest.mark.parametrize(
        "name,desc,structured_days,expected_bucket,expected_min",
        [
            (
                "ChatGPT Plus (28D warranty)",
                "No warranty for this product even if misused.",
                None,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus (28D warranty, no warranty for this product even if you violate terms)",
                "",
                None,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus (28D warranty)",
                "No warranty for ChatGPT Plus due to misuse.",
                None,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus (28D warranty)",
                "No warranty for this product.",
                28,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus - No warranty for this product",
                "Standard plan.",
                28,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus",
                "No warranty if password changed.",
                28,
                "conditional",
                28,
            ),
            (
                "ChatGPT Plus (no warranty for account deletion)",
                "",
                28,
                "conditional",
                28,
            ),
            (
                "ChatGPT Plus (28D warranty)",
                "No warranty for this account deletion.",
                None,
                "conditional",
                28,
            ),
            (
                "ChatGPT Plus (28D warranty, no warranty for this account deletion)",
                "",
                None,
                "conditional",
                28,
            ),
            (
                "ChatGPT Plus",
                "No warranty for this account deletion.",
                28,
                "conditional",
                28,
            ),
            (
                "ChatGPT Plus - No warranty for this account deletion",
                "",
                28,
                "conditional",
                28,
            ),
            (
                "ChatGPT Plus (28D warranty)",
                "No warranty for ChatGPT Plus password changes.",
                None,
                "conditional",
                28,
            ),
            (
                "ChatGPT Plus (28D warranty, no warranty for ChatGPT Plus password changes)",
                "",
                None,
                "conditional",
                28,
            ),
            (
                "ChatGPT Plus",
                "No warranty for ChatGPT Plus password changes.",
                28,
                "conditional",
                28,
            ),
            (
                "ChatGPT Plus - No warranty for ChatGPT Plus password changes",
                "",
                28,
                "conditional",
                28,
            ),
            (
                "ChatGPT Plus",
                "No warranty for this product including unused credits",
                28,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus",
                "No warranty for this product, including unused credits",
                28,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus - No warranty for this product including unused credits",
                "",
                28,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus",
                "No warranty for ChatGPT Plus including password changes",
                28,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus",
                "No warranty for ChatGPT Plus, including password changes",
                28,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus - No warranty for ChatGPT Plus including password changes",
                "",
                28,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus",
                "No warranty for password changes and this product",
                28,
                "conditional",
                None,
            ),
            (
                "ChatGPT Plus",
                "Full plan details.",
                28,
                "days_28_plus",
                28,
            ),
        ],
    )
    def test_structured_and_text_warranty_apply_same_denial_precedence(
        self,
        name: str,
        desc: str,
        structured_days: int | None,
        expected_bucket: str,
        expected_min: int | None,
    ) -> None:
        info = supplier_feed.resolve_warranty(name, desc, structured_days=structured_days)
        assert info.bucket == expected_bucket
        assert info.min_days == expected_min

    @pytest.mark.parametrize(
        ("structured_text", "expected_min"),
        [
            ("No warranty for this product including unused credits", None),
            ("No warranty for this product, including unused credits", None),
            ("No warranty for ChatGPT Plus including password changes", None),
            ("No warranty for ChatGPT Plus, including password changes", None),
            ("No warranty for this account deletion", 28),
            ("No warranty for ChatGPT Plus password changes", 28),
        ],
    )
    def test_structured_warranty_text_respects_whole_offer_denial_precedence(
        self, structured_text: str, expected_min: int | None
    ) -> None:
        info = supplier_feed.resolve_warranty(
            "ChatGPT Plus",
            "Standard plan.",
            structured_days=28,
            structured_text=structured_text,
        )
        assert info.min_days == expected_min


class TestReconciliationDiffHistoryAndLegacySafety:
    def test_full_catalog_diffs_skip_baseline_and_record_changes_and_retention(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=200,
                body=_envelope(
                    [
                        _prod(1, price=10.0, available=5),
                        _prod(2, price=20.0, available=0),
                        _prod(3, price=15.0, available=3),
                    ]
                ),
            ),
        )
        snap = supplier_feed.refresh_snapshot(key="primary")
        assert snap.item_count == 3
        assert SupplierItemChange.objects.count() == 0  # baseline flood suppressed

        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=200,
                body=_envelope(
                    [
                        _prod(1, price=8.0, available=5),  # price_drop
                        _prod(2, price=25.0, available=2),  # price_hike + restocked
                        _prod(4, price=12.0, available=1),  # added
                    ]
                ),
            ),
        )
        snap2 = supplier_feed.refresh_snapshot(key="primary")
        assert snap2.item_count == 3
        assert SupplierItem.objects.get(supplier=snap2, product_id="p-003").is_active is False
        kinds = set(SupplierItemChange.objects.values_list("kind", flat=True))
        assert kinds == {"price_drop", "price_hike", "restocked", "added", "removed"}

        old_ts = timezone.now() - datetime.timedelta(days=100)
        SupplierItemChange.objects.update(detected_at=old_ts)
        deleted = supplier_feed.purge_old_history(days=90)
        assert deleted >= 5
        assert SupplierItemChange.objects.count() == 0

    def test_an_offer_long_gone_is_neither_kept_nor_read_with_every_list(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)

        def receive(*numbers: int) -> SupplierSnapshot:
            body = _envelope([_prod(number, available=5) for number in numbers])
            monkeypatch.setattr(
                "apps.catalog.supplier_feed.fetch_upstream_products",
                lambda **kw: UpstreamResponse(status=200, body=body),
            )
            SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)
            return supplier_feed.refresh_snapshot(key="primary")

        def listed(**asked: Any) -> list[str]:
            offers = SupplierItem.objects.filter(**asked).order_by("product_id")
            return list(offers.values_list("product_id", flat=True))

        receive(1, 2, 3, 4)
        snap = receive(1)
        linked = SupplierItem.objects.get(product_id="p-004")
        PlanSupplierLink.objects.create(plan=_make_plan(), supplier_item=linked, priority=1)

        read: list[str] = []
        from_db = SupplierItem.from_db
        monkeypatch.setattr(
            SupplierItem,
            "from_db",
            lambda *row: (item := from_db(*row), read.append(item.product_id))[0],
        )
        receive(1, 2)
        assert set(read) == {"p-001", "p-002", "p-004"}, "the last one is on a plan"
        assert listed(is_active=True) == ["p-001", "p-002"], "one that returns is the same offer"
        assert SupplierItem.objects.filter(supplier=snap).count() == 4

        def gone_for(days: int) -> None:
            at = timezone.now() - datetime.timedelta(days=days)
            SupplierItem.objects.update(last_seen_at=at)
            SupplierItem.objects.filter(is_active=False).update(removed_at=at)

        gone_for(89)
        assert supplier_feed.purge_old_history() == 0
        gone_for(91)
        assert supplier_feed.purge_old_history() == 1
        assert listed() == ["p-001", "p-002", "p-004"], "what is on the list or on a plan stays"

        # A list of what is in stock alone calls an offer that left it sold out.
        SupplierItem.objects.exclude(product_id="p-001").update(stock_inferred_oos=True)
        assert supplier_feed.purge_old_history() == 1
        assert listed() == ["p-001", "p-004"]

    def test_the_last_changes_start_with_what_ran_out_and_the_largest_moves(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)

        def receive(*offers: Any) -> SupplierSnapshot:
            monkeypatch.setattr(
                "apps.catalog.supplier_feed.fetch_upstream_products",
                lambda **kw: UpstreamResponse(status=200, body=_envelope(list(offers))),
            )
            SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)
            return supplier_feed.refresh_snapshot(key="primary")

        receive(*(_prod(number, price=10.0, available=5) for number in (1, 2, 3, 4, 5, 6)))
        snapshot = receive(
            _prod(1, price=10.05, available=5),
            _prod(2, price=20.0, available=5),
            _prod(3, price=5.0, available=5),
            _prod(4, price=10.0, available=0),
            _prod(6, price=10.0, available=5),
            _prod(7, price=10.0, available=5),
        )
        rows = snapshot.last_diff_summary["highlights"]
        assert [(row["kind"], row["product_id"]) for row in rows] == [
            ("out_of_stock", "p-004"),
            ("removed", "p-005"),
            ("price_hike", "p-002"),
            ("price_hike", "p-001"),
            ("price_drop", "p-003"),
            ("added", "p-007"),
        ]
        # The page says how far each price moved, and a cent is not «0%».
        moved = [row["price_change"] for row in supplier_admin._last_changes({"highlights": rows})]
        assert moved == ["", "", "۱۰۰٪ بیشتر", "کمتر از ۱٪", "۵۰٪ کمتر", ""]

    def test_in_stock_only_and_empty_response_mark_inferred_oos_without_deleting(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings.SUPPLIER_CONNECTIONS = {
            "stock-shop": {
                "profile_key": "stock-shop",
                "adapter": "paginated_catalog_v1",
                "products_url": "https://stock.example/v1/products",
                "balance_url": "",
                "api_key": "stock-key",
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "in_stock_only",
            }
        }
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=200,
                body=json.dumps(
                    {
                        "items": [
                            {
                                "id": "s-1",
                                "name": "Item 1",
                                "price": "5",
                                "currency": "USD",
                                "available": 2,
                            },
                            {
                                "id": "s-2",
                                "name": "Item 2",
                                "price": "7",
                                "currency": "USD",
                                "available": 1,
                            },
                        ],
                        "has_more": False,
                        "total": 2,
                    }
                ).encode(),
            ),
        )
        snap = supplier_feed.refresh_snapshot(key="stock-shop")
        assert snap.item_count == 2

        SupplierSnapshot.objects.filter(key="stock-shop").update(last_attempted_at=None)
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=200,
                body=json.dumps(
                    {"items": [], "has_more": False, "total": 0, "currency": "USD"}
                ).encode(),
            ),
        )
        snap2 = supplier_feed.refresh_snapshot(key="stock-shop")
        assert snap2.item_count == 2
        items = list(SupplierItem.objects.filter(supplier=snap2).order_by("product_id"))
        assert all(it.is_active for it in items)
        assert all(it.stock_status == "out_of_stock" and it.stock_inferred_oos for it in items)
        assert not SupplierItemChange.objects.filter(kind="removed").exists()
        assert SupplierItemChange.objects.filter(kind="out_of_stock", inferred=True).count() == 2

    def test_non_usd_only_items_never_enter_legacy_snapshot_json(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings.SUPPLIER_CONNECTIONS = {
            "dual-shop": {
                "profile_key": "dual-shop",
                "adapter": "dual_currency_v1",
                "products_url": "https://dual.example/v1/products",
                "balance_url": "",
                "api_key": "dual-key",
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            }
        }
        body = json.dumps(
            {
                "shop": "s",
                "agent": False,
                "products": [
                    {
                        "id": "usd-item",
                        "categoryId": None,
                        "categoryName": "",
                        "name": "Dual Offer",
                        "kind": "account",
                        "priceBotVnd": "100000",
                        "priceCtvVnd": "0",
                        "priceUsdtCents": "399",
                        "quantityPrices": [],
                        "stock": 5,
                        "sold": 1,
                        "warrantyDays": 30,
                        "visible": True,
                        "description": "",
                    },
                    {
                        "id": "vnd-item",
                        "categoryId": None,
                        "categoryName": "",
                        "name": "VND Only Offer",
                        "kind": "account",
                        "priceBotVnd": "79000",
                        "priceCtvVnd": "0",
                        "priceUsdtCents": "0",
                        "quantityPrices": [],
                        "stock": 5,
                        "sold": 0,
                        "warrantyDays": 0,
                        "visible": True,
                        "description": "",
                    },
                ],
            }
        ).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=body),
        )
        snap = supplier_feed.refresh_snapshot(key="dual-shop")
        assert SupplierItem.objects.filter(supplier=snap).count() == 2
        assert [row["product_id"] for row in snap.items] == ["usd-item"]
        assert snap.items[0]["price_currency"] == "USD"
        assert snap.items[0]["price_amount"] == "3.99"


class TestOfferRankingAndLegacyReconciliation:
    def test_cheapest_available_ranks_unverified_and_stale_below_verified_fresh(self) -> None:
        now = timezone.now()
        fresh_ok = SupplierSnapshot.objects.create(
            key="fresh-ok", fetched_at=now - datetime.timedelta(minutes=30), sort_order=10
        )
        unverified = SupplierSnapshot.objects.create(
            key="unverified",
            fetched_at=now - datetime.timedelta(minutes=20),
            last_error_code="upstream_error",
            sort_order=20,
        )
        stale = SupplierSnapshot.objects.create(
            key="stale", fetched_at=now - datetime.timedelta(hours=8), sort_order=30
        )
        for sup, pid, price, cur, usd, stock in [
            (fresh_ok, "fresh-usd", Decimal("5.00"), "USD", Decimal("5.00"), "in_stock"),
            (fresh_ok, "fresh-manual", Decimal("1.00"), "USD", Decimal("1.00"), "manual"),
            (unverified, "unv-cheap", Decimal("0.50"), "USD", Decimal("0.50"), "in_stock"),
            (stale, "stale-cheap", Decimal("0.25"), "USD", Decimal("0.25"), "in_stock"),
            (fresh_ok, "unknown-usd", Decimal("0.10"), "USD", Decimal("0.10"), "unknown"),
            (fresh_ok, "vnd-only", Decimal("1000"), "VND", None, "in_stock"),
            (fresh_ok, "oos-usd", Decimal("0.01"), "USD", Decimal("0.01"), "out_of_stock"),
        ]:
            SupplierItem.objects.create(
                supplier=sup,
                product_id=pid,
                name=f"Offer {pid}",
                price_amount=price,
                price_currency=cur,
                usd_equivalent_price=usd,
                stock_status=stock,
                available=5 if stock == "in_stock" else (0 if stock == "out_of_stock" else None),
                section_key="chatgpt",
            )
        qs, counts = supplier_feed.query_supplier_items(sort="cheapest_available", now=now)
        ordered = list(qs.values_list("product_id", flat=True))
        assert counts == {"chatgpt": 7}
        assert ordered == [
            "fresh-usd",
            "fresh-manual",
            "stale-cheap",
            "unv-cheap",
            "unknown-usd",
            "vnd-only",
            "oos-usd",
        ]
        assert supplier_feed.supplier_freshness_state(unverified, now=now) == "unverified"
        assert supplier_feed.supplier_freshness_state(stale, now=now) == "stale"
        assert supplier_feed.supplier_freshness_state(fresh_ok, now=now) == "fresh"

    def test_post_clamp_search_trim_matches_server_query(self) -> None:
        raw = (" " * 5) + ("a" * 118) + (" " * 20)
        assert supplier_feed.clamp_search_query(raw) == "a" * 118

    def test_rollback_rate_edit_preserved_while_blank_new_row_keeps_shared_rate(self) -> None:
        SupplierSnapshot.objects.create(
            key="primary", fetched_at=timezone.now(), usdt_rate_toman=Decimal("95000")
        )
        supplier_feed.save_shared_usdt_rate(100_000)

        # Adding a brand-new manual row with NULL rate (e.g. from older image) must not wipe rate.
        SupplierSnapshot.objects.create(key="manual-new", usdt_rate_toman=None)
        assert supplier_feed.get_shared_usdt_rate() == 100_000

        # Editing primary's legacy column directly (simulating rollback edit) must survive.
        SupplierSnapshot.objects.filter(key="primary").update(usdt_rate_toman=Decimal("108000"))
        assert supplier_feed.get_shared_usdt_rate() == 108_000
        assert SupplierSettings.objects.get(id=1).usdt_rate_toman == Decimal("108000")

    def test_cli_read_supports_all_and_non_usd_only_supplier(self) -> None:
        import io
        import json

        from django.core.management import call_command

        now = timezone.now()
        usd_sup = SupplierSnapshot.objects.create(
            key="usd-cli", fetched_at=now, currency="USD", item_count=1, items=[]
        )
        vnd_sup = SupplierSnapshot.objects.create(
            key="vnd-cli", fetched_at=now, currency="VND", item_count=1, items=[]
        )
        SupplierItem.objects.create(
            supplier=usd_sup,
            product_id="u1",
            name="USD Offer",
            price_amount=Decimal("4.50"),
            price_currency="USD",
            usd_equivalent_price=Decimal("4.50"),
            stock_status="in_stock",
            available=3,
            section_key="chatgpt",
        )
        SupplierItem.objects.create(
            supplier=vnd_sup,
            product_id="v1",
            name="VND Offer",
            price_amount=Decimal("90000"),
            price_currency="VND",
            usd_equivalent_price=None,
            stock_status="in_stock",
            available=2,
            section_key="chatgpt",
        )

        out_all = io.StringIO()
        call_command(
            "supplier_catalog",
            "read",
            "--supplier",
            "all",
            "--sort",
            "cheapest_available",
            "--json",
            stdout=out_all,
        )
        data_all = json.loads(out_all.getvalue())
        assert [it["product_id"] for it in data_all["items"]] == ["u1", "v1"]

        out_vnd = io.StringIO()
        call_command("supplier_catalog", "read", "--supplier", "vnd-cli", "--json", stdout=out_vnd)
        data_vnd = json.loads(out_vnd.getvalue())
        assert len(data_vnd["items"]) == 1
        assert data_vnd["items"][0]["price_currency"] == "VND"
        assert data_vnd["items"][0]["estimated_toman"] is None


@pytest.mark.django_db
class TestAuditRegressionsBatchC:
    def test_cross_slot_secret_in_shop_a_response_never_persists(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret_a = "key-shop-alpha-111"  # noqa: S105
        secret_b = "key-shop-beta-222"  # noqa: S105
        settings.SUPPLIER_CONNECTIONS = {
            "shop-a": {
                "profile_key": "shop-a",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://a.example/v1/products",
                "balance_url": "",
                "api_key": secret_a,
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
            "shop-b": {
                "profile_key": "shop-b",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://b.example/v1/products",
                "balance_url": "",
                "api_key": secret_b,
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
        }
        leaked_body = _envelope([_prod(1, description=f"oops {secret_b} leaked")])
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=leaked_body),
        )
        job = supplier_feed.enqueue_supplier_refresh("shop-a")
        result = supplier_feed.run_supplier_refresh_job(job.pk)
        assert result is None
        job.refresh_from_db()
        assert job.status == SupplierRefreshJob.Status.FAILED
        assert job.error_code == "secret_echoed"
        snap = SupplierSnapshot.objects.get(key="shop-a")
        assert snap.items == []
        assert not SupplierItem.objects.filter(supplier=snap).exists()

    def test_shared_rate_survives_first_fetch_and_honors_old_image_clears(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)
        # 1. Save rate BEFORE first implicit primary creation/fetch -> rate must stay 100,000.
        supplier_feed.save_shared_usdt_rate(100_000)
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=_envelope([_prod(1)])),
        )
        job = supplier_feed.enqueue_supplier_refresh("primary")
        assert supplier_feed.run_supplier_refresh_job(job.pk) is not None
        assert supplier_feed.get_shared_usdt_rate() == 100_000

        # 2. Old-image clear on a non-primary mirrored profile clears the shared rate.
        second = supplier_feed.create_supplier(
            display_name="Second Shop", kind=SupplierSnapshot.Kind.TELEGRAM_BOT
        )
        assert second.rate_mirrored is True
        assert second.usdt_rate_toman == Decimal("100000")
        SupplierSnapshot.objects.filter(pk=second.pk).update(usdt_rate_toman=None)
        assert supplier_feed.get_shared_usdt_rate() is None
        assert SupplierSettings.objects.get(id=1).usdt_rate_toman is None

        # 3. Old-image clear on an unfetched mirrored primary profile also clears shared rate.
        SupplierSnapshot.objects.all().delete()
        SupplierSettings.objects.all().delete()
        supplier_feed.save_shared_usdt_rate(105_000)
        SupplierSnapshot.objects.create(
            key="primary",
            fetched_at=None,
            usdt_rate_toman=Decimal("105000"),
            rate_mirrored=True,
        )
        SupplierSnapshot.objects.filter(key="primary").update(usdt_rate_toman=None)
        assert supplier_feed.get_shared_usdt_rate() is None

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_rate_reconciliation_never_overwrites_newer_save(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from django.db import connections

        SupplierSnapshot.objects.create(
            key="primary", usdt_rate_toman=Decimal("100000"), rate_mirrored=True
        )
        supplier_feed.save_shared_usdt_rate(100_000)
        # Simulate rollback edit to 108,000 before reconciliation starts.
        SupplierSnapshot.objects.filter(key="primary").update(usdt_rate_toman=Decimal("108000"))

        entered_reconcile = threading.Event()
        allow_reconcile_lock = threading.Event()
        orig_lock = supplier_feed._get_or_create_locked_settings

        def gated_lock() -> SupplierSettings:
            if threading.current_thread().name == "reconciler":
                entered_reconcile.set()
                allow_reconcile_lock.wait(timeout=5.0)
            return orig_lock()

        monkeypatch.setattr(supplier_feed, "_get_or_create_locked_settings", gated_lock)

        errors: list[BaseException] = []

        def run_reconcile() -> None:
            close_old_connections()
            try:
                supplier_feed.reconcile_legacy_rate_if_needed()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connections.close_all()

        t = threading.Thread(target=run_reconcile, name="reconciler")
        t.start()
        assert entered_reconcile.wait(timeout=5.0)
        # Meanwhile owner commits 120,000 cleanly.
        supplier_feed.save_shared_usdt_rate(120_000)
        allow_reconcile_lock.set()
        t.join(timeout=5.0)
        assert not errors
        assert supplier_feed.get_shared_usdt_rate() == 120_000

    @pytest.mark.django_db(transaction=True)
    def test_overlapping_publication_and_recovery_never_deadlock(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from django.db import connections

        _configure_primary(settings)
        snap = SupplierSnapshot.objects.create(key="primary", fetched_at=timezone.now())
        job = supplier_feed.enqueue_supplier_refresh("primary")
        # Transition to RUNNING and expire claim so recovery and publication contend on both rows.
        SupplierRefreshJob.objects.filter(pk=job.pk).update(
            status=SupplierRefreshJob.Status.RUNNING, started_at=timezone.now()
        )
        SupplierSnapshot.objects.filter(pk=snap.pk).update(
            refresh_expires_at=timezone.now() - datetime.timedelta(seconds=5)
        )

        barrier = threading.Barrier(3)
        errors: list[BaseException] = []

        def run_pub() -> None:
            close_old_connections()
            try:
                barrier.wait(timeout=5.0)
                supplier_feed._publish_refresh_result_under_lock(
                    key="primary",
                    claim_token=job.token,
                    catalog_result=None,
                    balance_result=None,
                    err_code="",
                    retry_wait=None,
                    wallet_error_code="",
                    allow_drop=False,
                    confirm_drop_token=None,
                    job_id=job.pk,
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connections.close_all()

        def run_rec() -> None:
            close_old_connections()
            try:
                barrier.wait(timeout=5.0)
                supplier_feed.reconcile_stalled_jobs()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connections.close_all()

        def run_dup() -> None:
            close_old_connections()
            try:
                barrier.wait(timeout=5.0)
                supplier_feed.run_supplier_refresh_job(job.pk)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=run_pub),
            threading.Thread(target=run_rec),
            threading.Thread(target=run_dup),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
        assert not errors
        snap.refresh_from_db()
        assert snap.refresh_token == ""
        assert snap.last_error_code in ("claim_expired", "worker_interrupted")
        assert supplier_feed.supplier_freshness_state(snap) == "unverified"

    def test_claim_expiration_marks_offers_unverified_and_preserves_replacement_claim(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)
        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="primary",
            fetched_at=now - datetime.timedelta(minutes=5),
            items_synced_at=now - datetime.timedelta(minutes=5),
            last_error_code="",
        )
        assert supplier_feed.supplier_freshness_state(snap, now=now) == "fresh"

        # Case 1: Claim expires BEFORE worker starts -> claim cleared + offers become unverified.
        job1 = supplier_feed.enqueue_supplier_refresh("primary")
        SupplierSnapshot.objects.filter(pk=snap.pk).update(
            refresh_expires_at=now - datetime.timedelta(seconds=5)
        )
        assert supplier_feed.run_supplier_refresh_job(job1.pk) is None
        snap.refresh_from_db()
        job1.refresh_from_db()
        assert job1.status == SupplierRefreshJob.Status.FAILED
        assert job1.error_code == "claim_expired"
        assert snap.refresh_token == ""
        assert snap.last_error_code == "claim_expired"
        assert supplier_feed.supplier_freshness_state(snap, now=now) == "unverified"

        # Case 2: Claim expires BETWEEN fetch and publish -> claim cleared + unverified.
        SupplierSnapshot.objects.filter(pk=snap.pk).update(
            last_error_code="", last_attempted_at=None
        )
        job2 = supplier_feed.enqueue_supplier_refresh("primary")

        def expire_during_fetch(**kw: Any) -> UpstreamResponse:
            SupplierSnapshot.objects.filter(pk=snap.pk).update(
                refresh_expires_at=timezone.now() - datetime.timedelta(seconds=2)
            )
            return UpstreamResponse(status=200, body=_envelope([_prod(1)]))

        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products", expire_during_fetch
        )
        assert supplier_feed.run_supplier_refresh_job(job2.pk) is None
        snap.refresh_from_db()
        assert snap.refresh_token == ""
        assert snap.last_error_code == "claim_expired"
        assert supplier_feed.supplier_freshness_state(snap) == "unverified"

        # Case 3: Another newer job owns a live replacement claim -> old expired job preserves it.
        live_replacement_token = "replacement-claim-xyz"  # noqa: S105
        future_exp = timezone.now() + datetime.timedelta(seconds=90)
        SupplierSnapshot.objects.filter(pk=snap.pk).update(
            refresh_token=live_replacement_token,
            refresh_expires_at=future_exp,
            last_error_code="",
        )
        stale_job = SupplierRefreshJob.objects.create(
            supplier=snap,
            token="old-superseded-claim",  # noqa: S106
            status=SupplierRefreshJob.Status.QUEUED,
        )
        assert supplier_feed.run_supplier_refresh_job(stale_job.pk) is None
        snap.refresh_from_db()
        assert snap.refresh_token == live_replacement_token
        assert snap.last_error_code == ""

    def test_manual_profile_creation_reserves_all_configured_api_slots(self, settings: Any) -> None:
        from django.core.exceptions import ValidationError

        settings.SUPPLIER_CONNECTIONS = {
            "shop-c": {
                "profile_key": "shop-c",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://c.example/v1/products",
                "balance_url": "",
                "api_key": "key-c",
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
            "shop-c-2": {
                "profile_key": "shop-c-2",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://c2.example/v1/products",
                "balance_url": "",
                "api_key": "key-c2",
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
            "supplier": {
                "profile_key": "supplier",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://s.example/v1/products",
                "balance_url": "",
                "api_key": "key-s",
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
        }
        created_c = supplier_feed.create_supplier(
            display_name="Shop C", kind=SupplierSnapshot.Kind.TELEGRAM_BOT
        )
        assert created_c.key not in {"shop-c", "shop-c-2", "supplier"}
        assert created_c.catalog_mode == SupplierSnapshot.CatalogMode.MANUAL
        assert supplier_feed.is_api_configured_for(created_c.key) is False

        created_fa = supplier_feed.create_supplier(
            display_name="تأمین‌کننده فارسی", kind=SupplierSnapshot.Kind.MANUAL
        )
        assert created_fa.key not in {"shop-c", "shop-c-2", "supplier"}
        assert created_fa.catalog_mode == SupplierSnapshot.CatalogMode.MANUAL

        with pytest.raises(ValidationError):
            supplier_feed.create_supplier(
                display_name="Explicit", kind=SupplierSnapshot.Kind.MANUAL, key="shop-c"
            )

    def test_stale_drop_confirmation_rejected_even_on_small_drop(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=200, body=_envelope([_prod(i) for i in range(1, 26)])
            ),
        )
        supplier_feed.refresh_snapshot(key="primary")
        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)

        # Trigger drop warning to mint a confirmation token.
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=_envelope([_prod(1)])),
        )
        with pytest.raises(supplier_feed.SupplierFeedError):
            supplier_feed.refresh_snapshot(key="primary")
        snap = SupplierSnapshot.objects.get(key="primary")
        token = supplier_feed.drop_warning_token(snap)
        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)

        job = supplier_feed.enqueue_supplier_refresh("primary", confirm_drop_token=token)
        # Mutate warning revision AFTER enqueue, then return 20 items (only a 20% drop!).
        SupplierSnapshot.objects.filter(key="primary").update(
            last_error_at=timezone.now() + datetime.timedelta(seconds=10)
        )
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=200, body=_envelope([_prod(i) for i in range(1, 21)])
            ),
        )
        assert supplier_feed.run_supplier_refresh_job(job.pk) is None
        job.refresh_from_db()
        assert job.status == SupplierRefreshJob.Status.FAILED
        assert job.error_code == "stale_drop_confirmation"
        assert SupplierSnapshot.objects.get(key="primary").item_count == 25

        # Ordinary unconfirmed refresh with 25 -> 20 still succeeds.
        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)
        job_ok = supplier_feed.enqueue_supplier_refresh("primary")
        assert supplier_feed.run_supplier_refresh_job(job_ok.pk) is not None
        assert SupplierSnapshot.objects.get(key="primary").item_count == 20

    def test_empty_stock_only_baseline_inferred_oos_from_unknown_and_restock_badge_expiry(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings.SUPPLIER_CONNECTIONS = {
            "stock-shop": {
                "profile_key": "stock-shop",
                "adapter": "paginated_catalog_v1",
                "products_url": "https://stock.example/v1/items",
                "balance_url": "",
                "api_key": "key-stock",
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "in_stock_only",
            }
        }
        # Refresh 1: empty valid in_stock_only baseline.
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=200,
                body=json.dumps({"items": [], "has_more": False, "total": 0}).encode(),
            ),
        )
        snap = supplier_feed.refresh_snapshot(key="stock-shop")
        assert snap.last_diff_summary["baseline"] is True
        assert not SupplierItemChange.objects.filter(supplier=snap).exists()

        # Refresh 2: an offer arrives (stock unknown) -> NOT baseline, logs ADDED!
        SupplierSnapshot.objects.filter(pk=snap.pk).update(last_attempted_at=None)
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=200,
                body=json.dumps(
                    {
                        "items": [
                            {"id": "s-1", "name": "ChatGPT Offer", "price": "4", "currency": "USD"}
                        ],
                        "has_more": False,
                        "total": 1,
                    }
                ).encode(),
            ),
        )
        snap = supplier_feed.refresh_snapshot(key="stock-shop")
        assert snap.last_diff_summary["baseline"] is False
        assert SupplierItemChange.objects.filter(
            supplier=snap, product_id="s-1", kind=SupplierItemChange.Kind.ADDED
        ).exists()

        # Refresh 3: item disappears -> inferred OOS from unknown IS logged!
        SupplierSnapshot.objects.filter(pk=snap.pk).update(last_attempted_at=None)
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=200,
                body=json.dumps({"items": [], "has_more": False, "total": 0}).encode(),
            ),
        )
        supplier_feed.refresh_snapshot(key="stock-shop")
        assert SupplierItemChange.objects.filter(
            supplier=snap,
            product_id="s-1",
            kind=SupplierItemChange.Kind.OUT_OF_STOCK,
            inferred=True,
            old_stock_status="unknown",
        ).exists()

        # Refresh 4: item comes back in stock -> RESTOCKED logged + offer serializer surfaces cue!
        SupplierSnapshot.objects.filter(pk=snap.pk).update(last_attempted_at=None)
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=200,
                body=json.dumps(
                    {
                        "items": [
                            {
                                "id": "s-1",
                                "name": "ChatGPT Offer",
                                "price": "4",
                                "currency": "USD",
                                "available": 5,
                            }
                        ],
                        "has_more": False,
                        "total": 1,
                    }
                ).encode(),
            ),
        )
        supplier_feed.refresh_snapshot(key="stock-shop")
        item = SupplierItem.objects.select_related("supplier").get(supplier=snap, product_id="s-1")
        ser_now = supplier_feed.serialize_supplier_item(item, rate_toman=95_000, now=timezone.now())
        assert ser_now["change_hint"] == "restocked"
        assert ser_now["restocked_recently"] is True

        # After CHANGE_HINT_TTL (8 days later), offer badge expires while 90d history stays!
        future = timezone.now() + datetime.timedelta(days=8)
        ser_old = supplier_feed.serialize_supplier_item(item, rate_toman=95_000, now=future)
        assert ser_old["change_hint"] == ""
        assert ser_old["restocked_recently"] is False
        assert SupplierItemChange.objects.filter(
            supplier=snap, product_id="s-1", kind=SupplierItemChange.Kind.RESTOCKED
        ).exists()


@pytest.mark.django_db
class TestAuditRegressionsBatchD:
    def test_normalized_queries_and_panel_views_never_select_legacy_items_json(
        self, client: Any
    ) -> None:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.core.admin_site import PASSWORD_BACKEND

        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="primary",
            display_name="Primary Shop",
            currency="USD",
            item_count=2,
            fetched_at=now,
            items_synced_at=now,
            items=[{"product_id": "p1", "name": "Legacy Blob"}],
        )
        SupplierItem.objects.create(
            supplier=snap,
            product_id="p1",
            name="ChatGPT Plus",
            search_text="chatgpt plus p1",
            price_amount=Decimal("5.00"),
            price_currency="USD",
            usd_equivalent_price=Decimal("5.00"),
            stock_status="in_stock",
            available=3,
            section_key="chatgpt",
        )
        SupplierItemChange.objects.create(
            supplier=snap,
            product_id="p1",
            item_name="ChatGPT Plus",
            section_key="chatgpt",
            kind=SupplierItemChange.Kind.PRICE_DROP,
            old_price_amount=Decimal("6.00"),
            new_price_amount=Decimal("5.00"),
            old_currency="USD",
            new_currency="USD",
            detected_at=now,
        )

        with CaptureQueriesContext(connection) as ctx_items:
            qs, _ = supplier_feed.query_supplier_items()
            for obj in qs:
                supplier_feed.serialize_supplier_item(obj, rate_toman=95_000, now=now)
        assert not any('"catalog_suppliersnapshot"."items"' in q["sql"] for q in ctx_items)

        with CaptureQueriesContext(connection) as ctx_changes:
            for ch in supplier_feed.query_supplier_changes():
                _ = ch.supplier.label
        assert not any('"catalog_suppliersnapshot"."items"' in q["sql"] for q in ctx_changes)

        owner = User.objects.create_superuser("owner-sql-items@example.test", phone="09120000401")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        for url in (
            reverse("admin:catalog_product_supplier"),
            reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"}),
            reverse("admin:catalog_product_supplier_offers"),
            reverse("admin:catalog_product_supplier_changes"),
            reverse("admin:catalog_product_supplier_status"),
        ):
            with CaptureQueriesContext(connection) as ctx_view:
                resp = client.get(url)
            assert resp.status_code == 200
            assert not any(
                '"catalog_suppliersnapshot"."items"' in q["sql"] for q in ctx_view
            ), f"legacy items blob selected on {url}"

    def test_nul_bytes_in_search_and_filter_params_never_500(self, client: Any) -> None:
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.core.admin_site import PASSWORD_BACKEND

        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="primary",
            display_name="Primary Shop",
            currency="USD",
            item_count=1,
            fetched_at=now,
            items_synced_at=now,
        )
        SupplierItem.objects.create(
            supplier=snap,
            product_id="p-clean",
            name="ChatGPT Plus",
            search_text="chatgpt plus p-clean",
            product_type="account",
            price_amount=Decimal("5.00"),
            price_currency="USD",
            usd_equivalent_price=Decimal("5.00"),
            stock_status="in_stock",
            available=2,
            section_key="chatgpt",
        )
        owner = User.objects.create_superuser("owner-nul@example.test", phone="09120000402")
        client.force_login(owner, backend=PASSWORD_BACKEND)

        # Through middleware, %00 in URL query returns a clean 404 (never 500).
        for url in (
            reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"})
            + "?q=chatgpt%00plus&type=acc%00ount",
            reverse("admin:catalog_product_supplier_offers") + "?q=chatgpt%00&type=acc%00",
            reverse("admin:catalog_product_supplier_changes")
            + "?q=chatgpt%00&product_id=p-clean%00",
        ):
            resp = client.get(url)
            assert resp.status_code == 404

        # Direct query & view-layer calls with raw NUL/surrogate text sanitize cleanly (200).
        qs_items, _ = supplier_feed.query_supplier_items(
            q="chatgpt\x00plus", product_type="acc\x00ount", supplier_keys=["pri\x00mary"]
        )
        assert list(qs_items) == []
        qs_chg = supplier_feed.query_supplier_changes(
            q="chatgpt\x00", product_id="p-clean\x00", supplier_keys=["pri\x00mary"]
        )
        assert list(qs_chg) == []

        from django.contrib import admin
        from django.contrib.auth import BACKEND_SESSION_KEY
        from django.test import RequestFactory

        from apps.catalog import supplier_admin, supplier_offers_admin
        from apps.catalog.models import Product

        rf = RequestFactory()
        prod_admin = admin.site._registry[Product]
        for view_fn, path_url, extra_kw in (
            (
                supplier_admin.supplier_catalog_view,
                "/admin/catalog/product/supplier/primary/",
                {"supplier_key": "primary"},
            ),
            (
                supplier_offers_admin.supplier_offers_view,
                "/admin/catalog/product/suppliers/offers/",
                {},
            ),
            (
                supplier_admin.supplier_changes_view,
                "/admin/catalog/product/suppliers/changes/",
                {},
            ),
        ):
            req = rf.get(
                path_url, {"q": "chatgpt\x00", "type": "account\x00", "product_id": "p-clean\x00"}
            )
            req.user = owner
            req.session = {BACKEND_SESSION_KEY: PASSWORD_BACKEND}  # type: ignore[assignment]
            res = view_fn(prod_admin, req, **extra_kw)
            assert res.status_code == 200

    def test_failed_wallet_refresh_preserves_last_success_time_and_renders_stale_cue(
        self, client: Any, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.core.admin_site import PASSWORD_BACKEND

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_BALANCE_URL = "https://supplier.example/api/balance"
        settings.SUPPLIER_API_KEY = "valid-secret"

        # Refresh 1: catalog + wallet both succeed.
        def fetch_both_ok(**kw: Any) -> UpstreamResponse:
            if "balance" in kw["url"]:
                return UpstreamResponse(
                    status=200,
                    body=json.dumps(
                        {"success": True, "lang": "en", "currency": "USD", "balance": 42.5}
                    ).encode(),
                )
            return UpstreamResponse(status=200, body=_envelope([_prod(1)]))

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", fetch_both_ok)
        snap = supplier_feed.refresh_snapshot(key="primary")
        first_balance_time = snap.wallet_balance_updated_at
        assert first_balance_time is not None
        assert snap.wallet_balance_amount == Decimal("42.5")
        assert snap.wallet_error_code == ""

        # Refresh 2: catalog succeeds, wallet FAILS -> cached amount + updated_at preserved,
        # checked_at advances, wallet_error_code recorded, and both pages show stale/failed cue.
        SupplierSnapshot.objects.filter(pk=snap.pk).update(
            last_attempted_at=None,
            wallet_balance_updated_at=first_balance_time - datetime.timedelta(hours=2),
        )
        expected_old_updated_at = SupplierSnapshot.objects.get(pk=snap.pk).wallet_balance_updated_at

        def fetch_wallet_fail(**kw: Any) -> UpstreamResponse:
            if "balance" in kw["url"]:
                return UpstreamResponse(status=502, error_code="upstream_error")
            return UpstreamResponse(status=200, body=_envelope([_prod(1)]))

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", fetch_wallet_fail)
        snap2 = supplier_feed.refresh_snapshot(key="primary")
        assert snap2.wallet_balance_amount == Decimal("42.5")
        assert snap2.wallet_balance_updated_at == expected_old_updated_at
        assert snap2.wallet_checked_at is not None
        assert snap2.wallet_checked_at > expected_old_updated_at
        assert snap2.wallet_error_code == "upstream_error"

        owner = User.objects.create_superuser("owner-wallet-cue@example.test", phone="09120000403")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        dir_html = client.get(reverse("admin:catalog_product_supplier")).content.decode()
        detail_html = client.get(
            reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"})
        ).content.decode()
        assert "$42.50" in dir_html
        assert "به‌روز نشد، موجودی قبلی" in dir_html
        assert "$42.50" in detail_html
        assert "موجودی کیف پول به‌روز نشد" in detail_html

    def test_sql_nfc_name_sort_and_section_grouped_pagination_match_canonical_order(self) -> None:
        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="sort-shop",
            display_name="Sort Shop",
            currency="USD",
            item_count=4,
            fetched_at=now,
            items_synced_at=now,
        )
        # Canonically equivalent NFC vs NFD names must tie on name and fall through to source_index.
        SupplierItem.objects.create(
            supplier=snap,
            product_id="nfd-first",
            source_index=0,
            name="ChatGPT Cafe\u0301",
            price_amount=Decimal("9.00"),
            price_currency="USD",
            usd_equivalent_price=Decimal("9.00"),
            stock_status="in_stock",
            available=2,
            section_key="chatgpt",
        )
        SupplierItem.objects.create(
            supplier=snap,
            product_id="nfc-second",
            source_index=1,
            name="ChatGPT Caf\u00e9",
            price_amount=Decimal("2.00"),
            price_currency="USD",
            usd_equivalent_price=Decimal("2.00"),
            stock_status="in_stock",
            available=2,
            section_key="chatgpt",
        )
        SupplierItem.objects.create(
            supplier=snap,
            product_id="other-cheap",
            source_index=2,
            name="Zeta Cheap",
            price_amount=Decimal("1.00"),
            price_currency="USD",
            usd_equivalent_price=Decimal("1.00"),
            stock_status="in_stock",
            available=2,
            section_key="other",
        )
        qs_name, _ = supplier_feed.query_supplier_items(
            supplier_keys=["sort-shop"], sort="name", group_by_section=True, now=now
        )
        assert list(qs_name.values_list("product_id", flat=True)) == [
            "nfd-first",
            "nfc-second",
            "other-cheap",
        ]

        # Section-grouped price_asc keeps ChatGPT before Other; flat global puts $1 Other first.
        qs_grouped, _ = supplier_feed.query_supplier_items(
            supplier_keys=["sort-shop"], sort="price_asc", group_by_section=True, now=now
        )
        assert list(qs_grouped.values_list("product_id", flat=True)) == [
            "nfc-second",
            "nfd-first",
            "other-cheap",
        ]
        qs_global, _ = supplier_feed.query_supplier_items(
            supplier_keys=["sort-shop"], sort="price_asc", group_by_section=False, now=now
        )
        assert list(qs_global.values_list("product_id", flat=True)) == [
            "other-cheap",
            "nfc-second",
            "nfd-first",
        ]

    def test_persisted_name_sort_key_matches_python_fold_on_turkish_and_greek_unicode(
        self,
    ) -> None:
        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="unicode-shop",
            display_name="Unicode Shop",
            currency="USD",
            item_count=6,
            fetched_at=now,
            items_synced_at=now,
        )
        raw_rows = [
            ("e-accent", 0, "\u00c9clair Plan"),
            ("turkish-cap-i", 1, "\u0130stanbul Plan"),
            ("plain-i", 2, "ibis Plan"),
            ("plain-j", 3, "jupiter Plan"),
            ("greek-upper", 4, "\u039f\u0394\u03a5\u03a3\u03a3\u0395\u03a5\u03a3 Plan"),
            ("greek-final", 5, "\u03bf\u03b4\u03c5\u03c3\u03c3\u03b5\u03c5\u03c2 Plan"),
        ]
        for pid, idx, name in raw_rows:
            SupplierItem.objects.create(
                supplier=snap,
                product_id=pid,
                source_index=idx,
                name=name,
                price_amount=Decimal("5.00"),
                price_currency="USD",
                usd_equivalent_price=Decimal("5.00"),
                stock_status="in_stock",
                available=2,
                section_key="other",
            )
        qs, _ = supplier_feed.query_supplier_items(
            supplier_keys=["unicode-shop"], sort="name", group_by_section=False, now=now
        )
        sql_order = list(qs.values_list("product_id", flat=True))
        py_order = [
            pid
            for pid, _idx, _name in sorted(
                raw_rows, key=lambda r: (supplier_feed.fold_for_match(r[2]), r[1], r[0])
            )
        ]
        assert sql_order == py_order
        # Turkish dotted capital I ('i\u0307') must sit right after plain 'i', before 'j' and 'é'.
        assert sql_order.index("plain-i") < sql_order.index("turkish-cap-i")
        assert sql_order.index("turkish-cap-i") < sql_order.index("plain-j")
        assert sql_order.index("plain-j") < sql_order.index("e-accent")
        # Greek uppercase final sigma and lowercase final sigma fold identically -> tie by source_index.
        assert sql_order.index("greek-upper") < sql_order.index("greek-final")

    def test_encoded_cross_slot_secrets_never_persist_on_normal_refresh(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret_b = "Beta/Key 222"  # noqa: S105
        settings.SUPPLIER_CONNECTIONS = {
            "shop-a": {
                "profile_key": "shop-a",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://a.example/v1/products",
                "balance_url": "",
                "api_key": "Alpha-Key-111",
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
            "shop-b": {
                "profile_key": "shop-b",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://b.example/v1/products",
                "balance_url": "",
                "api_key": secret_b,
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
        }
        variants = [
            "Beta%2fKey%20222",  # lowercase hex
            "".join(f"%{ord(ch):02x}" for ch in secret_b),  # fully percent-encoded ASCII
            "%2542%2565%2574%2561%252fKey+222",  # nested mixed-case + plus space
        ]
        for variant in variants:
            SupplierSnapshot.objects.filter(key="shop-a").update(last_attempted_at=None)
            body = _envelope([_prod(1, description=f"leak {variant}")])
            monkeypatch.setattr(
                "apps.catalog.supplier_feed.fetch_upstream_products",
                lambda _b=body, **kw: UpstreamResponse(status=200, body=_b),
            )
            with pytest.raises(supplier_feed.SupplierFeedError) as exc:
                supplier_feed.refresh_snapshot(key="shop-a")
            assert exc.value.code == "secret_echoed", variant
            snap = SupplierSnapshot.objects.get(key="shop-a")
            assert snap.items == []
            assert not SupplierItem.objects.filter(supplier=snap).exists()

    def test_lost_broker_ack_preserves_completed_and_running_jobs_and_claims(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure_primary(settings)
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: (
                UpstreamResponse(
                    status=200,
                    body=json.dumps(
                        {"success": True, "lang": "en", "currency": "USD", "balance": 10}
                    ).encode(),
                )
                if "balance" in kw["url"]
                else UpstreamResponse(status=200, body=_envelope([_prod(1)]))
            ),
        )

        # 1. Delivered and completed before broker acknowledgement raises -> preserve SUCCEEDED.
        def deliver_and_drop_ack(job_pk: int) -> None:
            supplier_feed.run_supplier_refresh_job(job_pk)
            raise TimeoutError("lost redis ack after delivery")

        monkeypatch.setattr(
            "apps.catalog.supplier_queue.execute_supplier_refresh_job", deliver_and_drop_ack
        )
        job_done = supplier_feed.enqueue_supplier_refresh("primary")
        assert job_done.status == SupplierRefreshJob.Status.SUCCEEDED
        assert job_done.error_code == ""
        assert job_done.enqueued_at is not None
        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.last_error_code == ""
        assert snap.item_count == 1
        assert SupplierItem.objects.filter(supplier=snap, is_active=True).count() == 1

        # 2. Delivered and currently RUNNING when broker raises -> preserve RUNNING + live claim.
        SupplierSnapshot.objects.filter(pk=snap.pk).update(last_attempted_at=None)

        def start_and_drop_ack(job_pk: int) -> None:
            SupplierRefreshJob.objects.filter(pk=job_pk).update(
                status=SupplierRefreshJob.Status.RUNNING, started_at=timezone.now()
            )
            raise ConnectionResetError("redis socket closed after pop")

        monkeypatch.setattr(
            "apps.catalog.supplier_queue.execute_supplier_refresh_job", start_and_drop_ack
        )
        job_running = supplier_feed.enqueue_supplier_refresh("primary")
        assert job_running.status == SupplierRefreshJob.Status.RUNNING
        assert job_running.error_code == ""
        snap.refresh_from_db()
        assert snap.refresh_token == job_running.token
        assert snap.last_error_code == ""


class TestLargeBatchQueueAndStatusTracking:
    def test_slow_batch_queued_jobs_survive_long_wait_while_worker_makes_progress(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings.SUPPLIER_CONNECTIONS = {
            f"shop-{idx:02d}": {
                "profile_key": f"shop-{idx:02d}",
                "adapter": "buyer_envelope_v2",
                "products_url": f"https://shop-{idx:02d}.example/v2/products",
                "balance_url": "",
                "api_key": f"secret-{idx:02d}",
                "auth_header": "X-Buyer-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            }
            for idx in range(1, 5)
        }
        batch_id, queued, skipped = supplier_feed.enqueue_all_configured_refreshes()
        assert batch_id
        assert len(queued) == 4
        assert skipped == []

        # Queued rows wait without a prematurely ticking running lease.
        for job in queued:
            snap = SupplierSnapshot.objects.get(pk=job.supplier_id)
            assert snap.refresh_token == job.token
            assert snap.refresh_expires_at is None

        # Simulate a slow 1-worker batch: queued 12 minutes ago, first job just finished 20s ago.
        now = timezone.now()
        old_queue_time = now - datetime.timedelta(minutes=12)
        SupplierRefreshJob.objects.filter(batch_id=batch_id).update(
            queued_at=old_queue_time,
            enqueued_at=old_queue_time,
        )
        SupplierRefreshJob.objects.filter(pk=queued[0].pk).update(
            status=SupplierRefreshJob.Status.SUCCEEDED,
            started_at=now - datetime.timedelta(seconds=35),
            finished_at=now - datetime.timedelta(seconds=20),
        )
        SupplierSnapshot.objects.filter(pk=queued[0].supplier_id).update(
            refresh_token="",
            refresh_expires_at=None,
            fetched_at=now - datetime.timedelta(seconds=20),
        )

        # Worker is actively draining: reconcile must leave remaining queued jobs untouched.
        assert supplier_feed.reconcile_stalled_jobs() == 0

        # Next queued job transitions to RUNNING with a fresh 120s running lease and succeeds.
        seen_lease: list[datetime.datetime | None] = []

        def fetch_and_inspect(**kw: Any) -> UpstreamResponse:
            snap_live = SupplierSnapshot.objects.get(pk=queued[1].supplier_id)
            seen_lease.append(snap_live.refresh_expires_at)
            return UpstreamResponse(status=200, body=_envelope([_prod(1)]))

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", fetch_and_inspect)
        published = supplier_feed.run_supplier_refresh_job(queued[1].pk)
        assert published is not None
        assert len(seen_lease) == 1
        assert seen_lease[0] is not None
        assert seen_lease[0] > now + datetime.timedelta(seconds=60)
        queued[1].refresh_from_db()
        assert queued[1].status == SupplierRefreshJob.Status.SUCCEEDED

    def test_reconcile_stalled_jobs_recovers_idle_queued_jobs_when_worker_is_dead(
        self, settings: Any
    ) -> None:
        _configure_primary(settings)
        job = supplier_feed.enqueue_supplier_refresh("primary")
        stale_time = timezone.now() - datetime.timedelta(
            seconds=supplier_feed.QUEUE_IDLE_TIMEOUT_SECONDS + 30
        )
        SupplierRefreshJob.objects.filter(pk=job.pk).update(
            queued_at=stale_time,
            enqueued_at=stale_time,
        )

        # No running jobs and no recent worker activity -> recover dead queued job.
        recovered = supplier_feed.reconcile_stalled_jobs()
        assert recovered == 1
        job.refresh_from_db()
        snap = SupplierSnapshot.objects.get(key="primary")
        assert job.status == SupplierRefreshJob.Status.FAILED
        assert job.error_code == "worker_interrupted"
        assert snap.refresh_token == ""
        assert snap.refresh_expires_at is None
        assert snap.last_error_code == "worker_interrupted"

    def test_reconcile_stalled_jobs_clears_orphaned_null_expiry_claim(self) -> None:
        snap = SupplierSnapshot.objects.create(
            key="orphan-null",
            refresh_token="orphan-token-no-job",  # noqa: S106
            refresh_expires_at=None,
        )
        recovered = supplier_feed.reconcile_stalled_jobs()
        assert recovered == 1
        snap.refresh_from_db()
        assert snap.refresh_token == ""
        assert snap.last_error_code == "worker_interrupted"

    def test_enqueue_failed_refreshes_targets_only_errored_or_unfetched_suppliers(
        self, settings: Any
    ) -> None:
        settings.SUPPLIER_CONNECTIONS = {
            key: {
                "profile_key": key,
                "adapter": "buyer_envelope_v2",
                "products_url": f"https://{key}.example/v2/products",
                "balance_url": "",
                "api_key": f"secret-{key}",
                "auth_header": "X-Buyer-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            }
            for key in ("healthy", "errored", "unfetched")
        }
        now = timezone.now()
        SupplierSnapshot.objects.create(
            key="healthy",
            fetched_at=now - datetime.timedelta(minutes=5),
            last_error_code="",
        )
        SupplierSnapshot.objects.create(
            key="errored",
            fetched_at=now - datetime.timedelta(hours=1),
            last_error_code="timeout",
            last_error_at=now - datetime.timedelta(minutes=2),
        )
        batch_id, queued, skipped = supplier_feed.enqueue_failed_refreshes()
        assert batch_id
        assert skipped == []
        queued_keys = {SupplierSnapshot.objects.get(pk=job.supplier_id).key for job in queued}
        assert queued_keys == {"errored", "unfetched"}

    def test_refresh_all_preserves_batch_id_and_status_view_ignores_100_job_cap(
        self, client: Any, settings: Any
    ) -> None:
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.core.admin_site import PASSWORD_BACKEND

        owner = User.objects.create_superuser("owner-batch@example.test", phone="09120000499")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        settings.SUPPLIER_CONNECTIONS = {
            "shop-old": {
                "profile_key": "shop-old",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://old.example/v2/products",
                "balance_url": "",
                "api_key": "old-secret",
                "auth_header": "X-Buyer-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
            "shop-noisy": {
                "profile_key": "shop-noisy",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://noisy.example/v2/products",
                "balance_url": "",
                "api_key": "noisy-secret",
                "auth_header": "X-Buyer-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
        }
        snap_old = SupplierSnapshot.objects.create(key="shop-old", display_name="Shop Old")
        snap_noisy = SupplierSnapshot.objects.create(key="shop-noisy", display_name="Shop Noisy")
        base_t = timezone.now() - datetime.timedelta(hours=2)
        old_job = SupplierRefreshJob.objects.create(
            supplier=snap_old,
            token="old-finished-token",  # noqa: S106
            status=SupplierRefreshJob.Status.SUCCEEDED,
            queued_at=base_t,
            finished_at=base_t + datetime.timedelta(seconds=5),
        )
        # Create 115 newer jobs on shop-noisy so shop-old falls well past a global [:100] slice.
        SupplierRefreshJob.objects.bulk_create(
            [
                SupplierRefreshJob(
                    supplier=snap_noisy,
                    token=f"noisy-hist-{i:03d}",  # noqa: S106
                    status=SupplierRefreshJob.Status.SUCCEEDED,
                    queued_at=base_t + datetime.timedelta(seconds=10 + i),
                    finished_at=base_t + datetime.timedelta(seconds=11 + i),
                )
                for i in range(115)
            ]
        )

        # Verify status view still finds shop-old's latest job past 115 newer jobs.
        pre_status = client.get(reverse("admin:catalog_product_supplier_status")).json()
        by_key = {s["key"]: s for s in pre_status["suppliers"]}
        assert by_key["shop-old"]["job"] is not None
        assert by_key["shop-old"]["job"]["id"] == old_job.pk

        # Trigger Refresh All and verify redirect preserves ?batch=<id> and status reports batch progress.
        resp = client.post(reverse("admin:catalog_product_supplier_refresh_all"))
        assert resp.status_code == 302
        assert "batch=" in resp["Location"]
        batch_id = resp["Location"].split("batch=", 1)[1].split("&", 1)[0]
        assert len(batch_id) == 32

        status_data = client.get(
            f"{reverse('admin:catalog_product_supplier_status')}?batch={batch_id}"
        ).json()
        assert status_data["active_count"] == 2
        assert status_data["queued_count"] == 2
        assert status_data["running_count"] == 0
        assert status_data["batch"] == {
            "id": batch_id,
            "total": 2,
            "queued": 2,
            "running": 0,
            "succeeded": 0,
            "failed": 0,
            "done": 0,
        }

    def test_supplier_worker_threads_parser_validates_bounds(self) -> None:
        from django.core.exceptions import ImproperlyConfigured

        from config.settings.base import supplier_worker_threads

        assert supplier_worker_threads("") == 2
        assert supplier_worker_threads("6") == 6
        assert supplier_worker_threads("1") == 1
        assert supplier_worker_threads("12") == 12
        for bad in ("0", "-1", "13", "abc", "2.5"):
            with pytest.raises(ImproperlyConfigured):
                supplier_worker_threads(bad)

    def test_rejected_incomplete_paginated_and_parent_detail_refresh_preserves_prior_snapshot(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings.SUPPLIER_CONNECTIONS = {
            "shop-pag": {
                "profile_key": "shop-pag",
                "adapter": "paginated_catalog_v1",
                "products_url": "https://pag.example/v1/products",
                "balance_url": "",
                "api_key": "pag-secret",
                "auth_header": "X-API-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
            "shop-det": {
                "profile_key": "shop-det",
                "adapter": "parent_detail_v1",
                "products_url": "https://det.example/v2/products",
                "balance_url": "",
                "api_key": "det-secret",
                "auth_header": "X-API-Key",
                "auth_scheme": "header",
                "catalog_mode": "in_stock_only",
            },
        }
        prev_fetched = timezone.now() - datetime.timedelta(hours=1)
        pag_snap = SupplierSnapshot.objects.create(
            key="shop-pag",
            display_name="Paginated Shop",
            currency="USD",
            item_count=2,
            fetched_at=prev_fetched,
            items_synced_at=prev_fetched,
        )
        det_snap = SupplierSnapshot.objects.create(
            key="shop-det",
            display_name="Detail Shop",
            catalog_mode=SupplierSnapshot.CatalogMode.IN_STOCK_ONLY,
            currency="USD",
            item_count=2,
            fetched_at=prev_fetched,
            items_synced_at=prev_fetched,
        )
        for snap in (pag_snap, det_snap):
            SupplierItem.objects.bulk_create(
                [
                    SupplierItem(
                        supplier=snap,
                        product_id="keep-1",
                        source_index=0,
                        name="Keep Plan 1",
                        search_text="keep plan 1 keep-1",
                        product_type="account",
                        price_amount=Decimal("5.00"),
                        price_currency="USD",
                        usd_equivalent_price=Decimal("5.00"),
                        stock_status="in_stock",
                        available=7,
                        section_key="other",
                    ),
                    SupplierItem(
                        supplier=snap,
                        product_id="keep-2",
                        source_index=1,
                        name="Keep Plan 2",
                        search_text="keep plan 2 keep-2",
                        product_type="account",
                        price_amount=Decimal("9.00"),
                        price_currency="USD",
                        usd_equivalent_price=Decimal("9.00"),
                        stock_status="in_stock",
                        available=3,
                        section_key="other",
                    ),
                ]
            )

        def incomplete_fetch(**kw: Any) -> UpstreamResponse:
            url = kw["url"]
            if url == "https://pag.example/v1/products":
                return UpstreamResponse(
                    status=200,
                    body=json.dumps(
                        {
                            "has_more": True,
                            "data": {
                                "items": [
                                    {
                                        "id": "keep-1",
                                        "name": "Keep Plan 1",
                                        "price": "5.00",
                                        "currency": "USD",
                                        "stock": 7,
                                    }
                                ],
                                "has_more": False,
                                "total": 1,
                            },
                        }
                    ).encode(),
                )
            if url == "https://det.example/v2/products":
                return UpstreamResponse(
                    status=200,
                    body=json.dumps(
                        {
                            "has_more": True,
                            "data": [{"id": "grp_1", "title": "Group 1"}],
                            "meta": {"count": 1, "limit": 100, "offset": 0},
                        }
                    ).encode(),
                )
            return UpstreamResponse(
                status=200,
                body=json.dumps(
                    {
                        "data": {
                            "id": "grp_1",
                            "title": "Group 1",
                            "variants": [
                                {
                                    "id": "keep-1",
                                    "title": "Keep Plan 1",
                                    "prices": {"usd": 5.0},
                                    "in_stock": True,
                                    "available_quantity": 7,
                                }
                            ],
                        }
                    }
                ).encode(),
            )

        monkeypatch.setattr(supplier_feed, "fetch_upstream_products", incomplete_fetch)
        for key, snap in (("shop-pag", pag_snap), ("shop-det", det_snap)):
            job = supplier_feed.enqueue_supplier_refresh(key)
            assert supplier_feed.run_supplier_refresh_job(job.pk) is None
            job.refresh_from_db()
            snap.refresh_from_db()
            assert job.status == SupplierRefreshJob.Status.FAILED
            assert job.error_code == "incomplete_feed"
            assert snap.last_error_code == "incomplete_feed"
            assert snap.fetched_at == prev_fetched
            assert snap.item_count == 2
            kept = {
                it.product_id: (it.is_active, it.stock_status, it.stock_inferred_oos)
                for it in SupplierItem.objects.filter(supplier=snap)
            }
            assert kept == {
                "keep-1": (True, "in_stock", False),
                "keep-2": (True, "in_stock", False),
            }

    def test_parent_detail_byte_budget_overflow_preserves_prior_snapshot(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.supplier_adapters import parent_detail_v1

        monkeypatch.setattr(parent_detail_v1, "MAX_TOTAL_FEED_BYTES", 8_000)
        monkeypatch.setattr(parent_detail_v1, "DETAIL_FETCH_CONCURRENCY", 2)
        settings.SUPPLIER_CONNECTIONS = {
            "shop-det-budget": {
                "profile_key": "shop-det-budget",
                "adapter": "parent_detail_v1",
                "products_url": "https://det-budget.example/v2/products",
                "balance_url": "",
                "api_key": "det-budget-secret",
                "auth_header": "X-API-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            }
        }
        prev_fetched = timezone.now() - datetime.timedelta(hours=1)
        snap = SupplierSnapshot.objects.create(
            key="shop-det-budget",
            display_name="Detail Budget Shop",
            currency="USD",
            item_count=2,
            fetched_at=prev_fetched,
            items_synced_at=prev_fetched,
        )
        SupplierItem.objects.bulk_create(
            [
                SupplierItem(
                    supplier=snap,
                    product_id="prior-1",
                    source_index=0,
                    name="Prior Plan 1",
                    search_text="prior plan 1 prior-1",
                    product_type="account",
                    price_amount=Decimal("4.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("4.00"),
                    stock_status="in_stock",
                    available=5,
                    section_key="other",
                ),
                SupplierItem(
                    supplier=snap,
                    product_id="prior-2",
                    source_index=1,
                    name="Prior Plan 2",
                    search_text="prior plan 2 prior-2",
                    product_type="account",
                    price_amount=Decimal("8.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("8.00"),
                    stock_status="in_stock",
                    available=2,
                    section_key="other",
                ),
            ]
        )

        detail_calls = 0
        call_lock = threading.Lock()
        parents = [{"id": f"grp_{i}", "title": f"Group {i}"} for i in range(6)]
        list_body = json.dumps(
            {"data": parents, "meta": {"count": 6, "limit": 100, "offset": 0}}
        ).encode()

        def overflow_fetch(**kw: Any) -> UpstreamResponse:
            nonlocal detail_calls
            if kw["url"] == "https://det-budget.example/v2/products":
                return UpstreamResponse(status=200, body=list_body)
            with call_lock:
                detail_calls += 1
            pid = kw["url"].rsplit("/", 1)[-1]
            body = json.dumps(
                {
                    "data": {
                        "id": pid,
                        "title": pid,
                        "variants": [
                            {
                                "id": f"v_{pid}",
                                "title": f"Offer {pid}",
                                "description": "d" * 3500,
                                "prices": {"usd": 3.0},
                                "in_stock": True,
                                "available_quantity": 2,
                            }
                        ],
                    }
                }
            ).encode()
            return UpstreamResponse(status=200, body=body)

        monkeypatch.setattr(supplier_feed, "fetch_upstream_products", overflow_fetch)
        job = supplier_feed.enqueue_supplier_refresh("shop-det-budget")
        assert supplier_feed.run_supplier_refresh_job(job.pk) is None
        job.refresh_from_db()
        snap.refresh_from_db()
        assert job.status == SupplierRefreshJob.Status.FAILED
        assert job.error_code == "invalid_payload"
        assert snap.last_error_code == "invalid_payload"
        assert snap.fetched_at == prev_fetched
        assert snap.item_count == 2
        assert detail_calls < 6
        assert sorted(
            SupplierItem.objects.filter(supplier=snap, is_active=True).values_list(
                "product_id", flat=True
            )
        ) == ["prior-1", "prior-2"]

    def test_positive_offset_on_single_shot_feed_preserves_prior_snapshot(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings.SUPPLIER_CONNECTIONS = {
            "shop-flat-offset": {
                "profile_key": "shop-flat-offset",
                "adapter": "flat_catalog_v1",
                "products_url": "https://flat-offset.example/v1/products",
                "balance_url": "",
                "api_key": "flat-offset-secret",
                "auth_header": "X-API-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            }
        }
        prev_fetched = timezone.now() - datetime.timedelta(hours=1)
        snap = SupplierSnapshot.objects.create(
            key="shop-flat-offset",
            display_name="Flat Offset Shop",
            currency="USD",
            item_count=2,
            fetched_at=prev_fetched,
            items_synced_at=prev_fetched,
        )
        SupplierItem.objects.bulk_create(
            [
                SupplierItem(
                    supplier=snap,
                    product_id="keep-1",
                    source_index=0,
                    name="Keep Plan 1",
                    search_text="keep plan 1 keep-1",
                    product_type="account",
                    price_amount=Decimal("5.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("5.00"),
                    stock_status="in_stock",
                    available=4,
                    section_key="other",
                ),
                SupplierItem(
                    supplier=snap,
                    product_id="keep-2",
                    source_index=1,
                    name="Keep Plan 2",
                    search_text="keep plan 2 keep-2",
                    product_type="account",
                    price_amount=Decimal("9.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("9.00"),
                    stock_status="in_stock",
                    available=3,
                    section_key="other",
                ),
            ]
        )

        partial_offset_body = json.dumps(
            {
                "products": [
                    {
                        "id": "keep-2",
                        "name": "Keep Plan 2",
                        "price": "9.00",
                        "currency": "USD",
                        "stock": 3,
                    }
                ],
                "pagination": {"offset": 1, "has_more": False},
            }
        ).encode()
        monkeypatch.setattr(
            supplier_feed,
            "fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=partial_offset_body),
        )

        job = supplier_feed.enqueue_supplier_refresh("shop-flat-offset")
        assert supplier_feed.run_supplier_refresh_job(job.pk) is None
        job.refresh_from_db()
        snap.refresh_from_db()
        assert job.status == SupplierRefreshJob.Status.FAILED
        assert job.error_code == "incomplete_feed"
        assert snap.last_error_code == "incomplete_feed"
        assert snap.fetched_at == prev_fetched
        assert snap.item_count == 2
        assert sorted(
            SupplierItem.objects.filter(supplier=snap, is_active=True).values_list(
                "product_id", flat=True
            )
        ) == ["keep-1", "keep-2"]

    def test_cli_refresh_respects_queued_claim_and_recovers_expired_running_lease(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from django.core.management import call_command
        from django.core.management.base import CommandError

        _configure_primary(settings)
        job = supplier_feed.enqueue_supplier_refresh("primary")
        SupplierSnapshot.objects.filter(key="primary").update(
            last_attempted_at=timezone.now() - datetime.timedelta(seconds=60)
        )

        def ok_fetch(**kw: Any) -> UpstreamResponse:
            if "balance" in kw["url"]:
                return UpstreamResponse(
                    status=200,
                    body=json.dumps(
                        {"success": True, "balance": {"amount": 10, "currency": "USD"}}
                    ).encode(),
                )
            return UpstreamResponse(status=200, body=_envelope([_prod(1), _prod(2)]))

        monkeypatch.setattr(supplier_feed, "fetch_upstream_products", ok_fetch)

        # CLI must not steal a waiting queued job's null-expiry claim after cooldown passes.
        with pytest.raises(CommandError, match="refresh_in_progress"):
            call_command("supplier_catalog", "refresh", "--supplier", "primary")

        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.refresh_token == job.token
        assert snap.refresh_expires_at is None

        # The original queued job still completes cleanly when a worker picks it up.
        assert supplier_feed.run_supplier_refresh_job(job.pk) is not None
        job.refresh_from_db()
        assert job.status == SupplierRefreshJob.Status.SUCCEEDED

        # A genuinely expired running lease must still be recoverable by the CLI.
        SupplierSnapshot.objects.filter(key="primary").update(
            refresh_token="expired-running-lease",  # noqa: S106
            refresh_expires_at=timezone.now() - datetime.timedelta(seconds=10),
            last_attempted_at=timezone.now() - datetime.timedelta(seconds=60),
        )
        call_command("supplier_catalog", "refresh", "--supplier", "primary")
        snap.refresh_from_db()
        assert snap.refresh_token == ""
        assert snap.refresh_expires_at is None
        assert snap.item_count == 2
