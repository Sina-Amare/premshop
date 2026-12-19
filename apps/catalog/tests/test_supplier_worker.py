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

from apps.catalog import supplier_feed
from apps.catalog.models import (
    SupplierItem,
    SupplierItemChange,
    SupplierRefreshJob,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.catalog.supplier_adapters import UpstreamResponse
from apps.catalog.supplier_queue import SUPPLIER_HUEY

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

    def test_manual_profile_creation_reserves_all_configured_api_slots(
        self, settings: Any
    ) -> None:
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
            lambda **kw: UpstreamResponse(status=200, body=_envelope([_prod(i) for i in range(1, 26)])),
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
            lambda **kw: UpstreamResponse(status=200, body=_envelope([_prod(i) for i in range(1, 21)])),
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
                        "items": [{"id": "s-1", "name": "ChatGPT Offer", "price": "4", "currency": "USD"}],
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
