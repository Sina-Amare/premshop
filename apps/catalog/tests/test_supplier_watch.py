"""Acceptance, concurrency, security, discount, and migration tests for supplier watch."""

from __future__ import annotations

import re
import threading
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from cryptography.fernet import Fernet
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db import close_old_connections, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog import supplier_feed, supplier_watch
from apps.catalog.models import (
    Category,
    Plan,
    PlanSupplierLink,
    PlanWatchState,
    Product,
    ProductSection,
    SupplierAlert,
    SupplierItem,
    SupplierRefreshJob,
    SupplierSnapshot,
)
from apps.catalog.supplier_adapters import AdapterCatalogResult, NormalizedSupplierItem
from apps.core import telegram
from apps.orders import services as order_services
from apps.orders.models import DiscountCode
from apps.orders.services import OrderLine


@pytest.fixture
def owner_user(db: Any) -> User:
    return User.objects.create_superuser(phone="+989120000001")


@pytest.fixture
def staff_user(db: Any) -> User:
    return User.objects.create_user(phone="+989120000002", is_staff=True)


def _make_plan(
    *,
    slug: str = "chatgpt-plus-watch",
    status: str = Product.Status.ACTIVE,
    delivery_type: str = Product.DeliveryType.READY_ACCOUNT,
    warranty: str = Product.Warranty.DAYS_28,
    max_quantity: int = 1,
    cost_price: int = 2_000_000,
    sale_price: int = 3_800_000,
    promo_price: int | None = None,
    promo_starts_at: Any = None,
    promo_ends_at: Any = None,
    input_type: str = Plan.InputType.NONE,
    telegram_required: bool = False,
) -> Plan:
    category, _ = Category.objects.get_or_create(slug="ai-watch", defaults={"name": "هوش مصنوعی"})
    product = Product.objects.create(
        category=category,
        name="ChatGPT Plus",
        slug=slug,
        short_description="دسترسی به مدل‌های پیشرفته و کدنویسی با Codex.",
        usage_notes="- این پلن اکانت آماده است.",
        refund_note="در صورت از دسترس خارج شدن، روزهای باقی‌مانده برگردانده می‌شود.",
        delivery_type=delivery_type,
        warranty=warranty,
        status=status,
    )
    ProductSection.objects.create(
        product=product,
        kind=ProductSection.Kind.INCLUDES,
        title="کدنویسی با Codex",
        body="سهمیه‌ی استفاده از Codex فعال است.",
        sort_order=1,
    )
    return Plan.objects.create(
        product=product,
        title="۱ ماهه",
        duration_days=30,
        cost_price=Decimal(cost_price),
        sale_price=Decimal(sale_price),
        promo_price=Decimal(promo_price) if promo_price is not None else None,
        promo_starts_at=promo_starts_at,
        promo_ends_at=promo_ends_at,
        max_quantity=max_quantity,
        input_type=input_type,
        telegram_required=telegram_required,
        requires_customer_input=input_type != Plan.InputType.NONE,
    )


def _make_supplier_and_item(
    *,
    key: str = "sup_a",
    product_id: str = "offer-1",
    name: str = "ChatGPT Plus 1M (28D warranty)",
    description: str = "Full 28D warranty. Use Codex freely.",
    price: str = "6.8200",
    currency: str = "USD",
    usd_price: str | None = "6.8200",
    stock_status: str = "in_stock",
    available: int | None = 10,
    min_quantity: int = 1,
    max_quantity: int | None = None,
    product_type: str = "account",
    warranty_bucket: str = "days_28_plus",
    warranty_min_days: int | None = 28,
    catalog_mode: str = SupplierSnapshot.CatalogMode.FULL,
    fetched_at: Any = "now",
    last_error_code: str = "",
    wallet_error_code: str = "",
    stock_inferred_oos: bool = False,
    is_active: bool = True,
    purchase_requirements: dict[str, Any] | None = None,
) -> tuple[SupplierSnapshot, SupplierItem]:
    ts = timezone.now() if fetched_at == "now" else fetched_at
    snap, _ = SupplierSnapshot.objects.update_or_create(
        key=key,
        defaults={
            "display_name": f"Supplier {key}",
            "catalog_mode": catalog_mode,
            "currency": currency,
            "fetched_at": ts,
            "last_error_code": last_error_code,
            "wallet_error_code": wallet_error_code,
            "item_count": 10,
        },
    )
    item = SupplierItem.objects.create(
        supplier=snap,
        product_id=product_id,
        is_active=is_active,
        name=name,
        description=description,
        price_amount=Decimal(price),
        price_currency=currency,
        usd_equivalent_price=Decimal(usd_price) if usd_price is not None else None,
        stock_status=stock_status,
        available=available,
        stock_inferred_oos=stock_inferred_oos,
        min_quantity=min_quantity,
        max_quantity=max_quantity,
        product_type=product_type,
        warranty_bucket=warranty_bucket,
        warranty_min_days=warranty_min_days,
        purchase_requirements=purchase_requirements or {},
    )
    return snap, item


@pytest.mark.django_db
def test_five_distinct_offer_readings_and_kali_wallet_timeout_parity() -> None:
    now = timezone.now()
    _, in_stock = _make_supplier_and_item(key="s1", product_id="p1", available=87)
    r1 = supplier_watch.classify_offer_reading(
        in_stock, in_stock.supplier, watch_interval_minutes=15, now=now
    )
    assert r1.state == "fresh_in_stock" and not r1.has_wallet_warning

    # Kali job 252 scenario: catalog succeeded, wallet balance timed out.
    _, kali = _make_supplier_and_item(
        key="kali", product_id="p2", available=368, wallet_error_code="timeout"
    )
    r_kali = supplier_watch.classify_offer_reading(
        kali, kali.supplier, watch_interval_minutes=15, now=now
    )
    assert r_kali.state == "fresh_in_stock"
    assert r_kali.has_wallet_warning is True
    assert r_kali.wallet_error_code == "timeout"

    _, manual = _make_supplier_and_item(
        key="s_man", product_id="p3", stock_status="manual", available=None
    )
    assert (
        supplier_watch.classify_offer_reading(
            manual, manual.supplier, watch_interval_minutes=15, now=now
        ).state
        == "fresh_manual"
    )

    _, oos = _make_supplier_and_item(
        key="s_oos", product_id="p4", stock_status="out_of_stock", available=0
    )
    assert (
        supplier_watch.classify_offer_reading(
            oos, oos.supplier, watch_interval_minutes=15, now=now
        ).state
        == "confirmed_oos"
    )

    _, inferred = _make_supplier_and_item(
        key="s_inf",
        product_id="p5",
        catalog_mode=SupplierSnapshot.CatalogMode.IN_STOCK_ONLY,
        stock_status="out_of_stock",
        available=0,
        stock_inferred_oos=True,
    )
    assert (
        supplier_watch.classify_offer_reading(
            inferred, inferred.supplier, watch_interval_minutes=15, now=now
        ).state
        == "inferred_oos"
    )

    _, cat_timeout = _make_supplier_and_item(
        key="s_err", product_id="p6", available=40, last_error_code="timeout"
    )
    r_err = supplier_watch.classify_offer_reading(
        cat_timeout, cat_timeout.supplier, watch_interval_minutes=15, now=now
    )
    assert r_err.state == "unknown" and r_err.freshness == "unverified"

    _, stale = _make_supplier_and_item(
        key="s_stale", product_id="p7", available=40, fetched_at=now - timedelta(minutes=46)
    )
    r_stale = supplier_watch.classify_offer_reading(
        stale, stale.supplier, watch_interval_minutes=15, now=now
    )
    assert r_stale.state == "unknown" and r_stale.freshness == "stale"


@pytest.mark.django_db
def test_uniform_usability_rule_margin_driving_and_bidirectional_invalidation(
    owner_user: User,
) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(max_quantity=3, sale_price=3_800_000)
    _, primary_item = _make_supplier_and_item(key="sup_p", product_id="o_p", available=5)
    link_p = supplier_watch.add_plan_link(plan.pk, primary_item.pk)

    # 1. Unverified primary with fresh stock -> unusable, margin unknown!
    links = [PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=link_p.pk)]
    supply = supplier_watch.evaluate_plan_supply(plan, links, watch_interval_minutes=15)
    assert supply.supply_state == PlanWatchState.SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP
    assert supply.margin_driving_eval is None
    margin = supplier_watch.evaluate_plan_margin(
        plan, supply.margin_driving_eval, usdt_rate_toman=290_000
    )
    assert margin.margin_state == PlanWatchState.MarginState.UNKNOWN
    assert margin.estimated_cost is None

    # Verify primary -> now usable and drives margin.
    supplier_watch.verify_plan_link(link_p.pk, user=owner_user, note="Verified")
    links = [PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=link_p.pk)]
    supply = supplier_watch.evaluate_plan_supply(plan, links, watch_interval_minutes=15)
    assert supply.supply_state == PlanWatchState.SupplyState.PRIMARY_USABLE
    assert supply.margin_driving_eval is not None

    # 2. Insufficient quantity (available=2 < plan.max_quantity=3) with no ready backup.
    primary_item.available = 2
    primary_item.save(update_fields=["available"])
    links = [PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=link_p.pk)]
    supply = supplier_watch.evaluate_plan_supply(plan, links, watch_interval_minutes=15)
    assert supply.supply_state == PlanWatchState.SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP
    assert "insufficient_quantity" in supply.primary_eval.reasons  # type: ignore[union-attr]
    assert supply.margin_driving_eval is None

    # 3. Supplier offer with min_quantity=2 (when customer can buy 1) -> refused & unusable.
    _, min2_item = _make_supplier_and_item(
        key="sup_min2", product_id="o_min2", available=20, min_quantity=2
    )
    link_min2 = supplier_watch.add_plan_link(plan.pk, min2_item.pk)
    with pytest.raises(supplier_watch.WatchServiceError) as exc_info:
        supplier_watch.verify_plan_link(link_min2.pk, user=owner_user)
    assert exc_info.value.code == "incompatible_min_quantity"
    supplier_watch.remove_plan_link(link_min2.pk)

    # 4. Primary OOS + Backup unknown (catalog timeout) -> no_confirmed_backup, NOT all_supply_oos!
    primary_item.stock_status = "out_of_stock"
    primary_item.available = 0
    primary_item.save(update_fields=["stock_status", "available"])
    sup_b, backup_item = _make_supplier_and_item(
        key="sup_b", product_id="o_b", price="11.5000", usd_price="11.5000", available=10
    )
    link_b = supplier_watch.add_plan_link(plan.pk, backup_item.pk)
    supplier_watch.verify_plan_link(link_b.pk, user=owner_user)
    sup_b.last_error_code = "timeout"
    sup_b.save(update_fields=["last_error_code"])

    links = list(
        PlanSupplierLink.objects.select_related("supplier_item__supplier")
        .filter(plan=plan)
        .order_by("priority")
    )
    supply = supplier_watch.evaluate_plan_supply(plan, links, watch_interval_minutes=15)
    assert supply.supply_state == PlanWatchState.SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP
    assert supply.supply_state != PlanWatchState.SupplyState.ALL_SUPPLY_OOS

    # 5. Controlled ready-backup failover: backup clears timeout -> backup ready & drives margin!
    sup_b.last_error_code = ""
    sup_b.fetched_at = timezone.now()
    sup_b.save(update_fields=["last_error_code", "fetched_at"])
    links = list(
        PlanSupplierLink.objects.select_related("supplier_item__supplier")
        .filter(plan=plan)
        .order_by("priority")
    )
    supply = supplier_watch.evaluate_plan_supply(plan, links, watch_interval_minutes=15)
    assert supply.supply_state == PlanWatchState.SupplyState.PRIMARY_UNUSABLE_BACKUP_READY
    assert supply.margin_driving_eval is not None
    assert supply.margin_driving_eval.link.pk == link_b.pk
    margin = supplier_watch.evaluate_plan_margin(
        plan, supply.margin_driving_eval, usdt_rate_toman=290_000
    )
    assert margin.estimated_cost == 3_335_000
    assert margin.driving_role == "backup"

    # 6. Bidirectional invalidation: supplier description change AND shop promise change.
    backup_item.description = "Changed to 24H warranty only"
    backup_item.save(update_fields=["description"])
    links = list(
        PlanSupplierLink.objects.select_related("supplier_item__supplier")
        .filter(plan=plan)
        .order_by("priority")
    )
    supply = supplier_watch.evaluate_plan_supply(plan, links, watch_interval_minutes=15)
    assert supply.link_evals[1].verification_status == "offer_drifted"
    assert not supply.link_evals[1].usable

    # Re-verify backup, then edit shop Product warranty -> promise_drifted!
    supplier_watch.verify_plan_link(link_b.pk, user=owner_user)
    plan.product.warranty = Product.Warranty.FULL_PERIOD
    plan.product.save(update_fields=["warranty"])
    plan.refresh_from_db()
    links = list(
        PlanSupplierLink.objects.select_related("supplier_item__supplier")
        .filter(plan=plan)
        .order_by("priority")
    )
    supply = supplier_watch.evaluate_plan_supply(plan, links, watch_interval_minutes=15)
    assert supply.link_evals[1].verification_status == "promise_drifted"
    assert not supply.link_evals[1].usable


@pytest.mark.django_db
def test_checkout_exact_discount_analysis_and_cart_dependent_warning(owner_user: User) -> None:
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    plan_a = _make_plan(slug="item-a", cost_price=800_000, sale_price=1_000_000)
    plan_b = _make_plan(slug="item-b", cost_price=500_000, sale_price=1_000_000)
    _, item_a = _make_supplier_and_item(
        key="sup_da", product_id="oa", price="3.0000", usd_price="3.0000"
    )
    lnk = supplier_watch.add_plan_link(plan_a.pk, item_a.pk)
    supplier_watch.verify_plan_link(lnk.pk, user=owner_user)

    # 900,000 fixed code scoped ONLY to plan_a's product with min_order_amount=2,000,000.
    scoped_code = DiscountCode.objects.create(
        code="FIX900K",
        kind=DiscountCode.Kind.FIXED,
        value=Decimal(900_000),
        scope=DiscountCode.Scope.SELECTED,
        min_order_amount=Decimal(2_000_000),
        is_active=True,
    )
    scoped_code.products.add(plan_a.product)

    # Also a 20% global code with no minimum -> applies to concrete 1-unit cart (800,000 < 870,000 cost).
    DiscountCode.objects.create(
        code="ALL20",
        kind=DiscountCode.Kind.PERCENT,
        value=Decimal(20),
        scope=DiscountCode.Scope.ALL,
        is_active=True,
    )

    # Verify checkout allocates ALL 900,000 to item_a in a 2-item cart -> 100,000 payable for item_a!
    buyer = User.objects.create_user(phone="+989120000099")
    quote = order_services.quote_order(
        user=buyer,
        lines=[OrderLine(plan=plan_a, quantity=1), OrderLine(plan=plan_b, quantity=1)],
        discount_code="FIX900K",
    )
    assert quote.subtotal == Decimal(2_000_000)
    assert quote.discount == Decimal(900_000)
    shares = order_services.discount_shares({1: Decimal(1_000_000)}, quote.discount)
    assert Decimal(1_000_000) - shares[1] == Decimal(100_000)

    # Margin evaluation reports exact 800,000 net price for ALL20 (1-unit cart) and panel warning ONLY for FIX900K.
    links = [PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=lnk.pk)]
    supply = supplier_watch.evaluate_plan_supply(plan_a, links, watch_interval_minutes=15, now=now)
    margin = supplier_watch.evaluate_plan_margin(
        plan_a, supply.margin_driving_eval, usdt_rate_toman=290_000, at=now
    )
    assert margin.estimated_cost == 870_000
    assert (
        margin.margin_state == PlanWatchState.MarginState.HEALTHY
    )  # pre-code 1,000,000 >= 870,000
    assert [c.code for c in margin.single_unit_codes] == ["ALL20"]
    assert margin.single_unit_codes[0].net_price == Decimal(800_000)
    assert margin.single_unit_codes[0].below_cost is True
    assert margin.single_unit_codes[0].loss_amount == Decimal(70_000)
    assert [w.code for w in margin.cart_dependent_warnings] == ["FIX900K"]


@pytest.mark.django_db
def test_only_the_owner_reads_the_supplier_in_a_history(client: Client, owner_user: User) -> None:
    """An approved price writes the supplier, its quote and the rate into the histories of the
    plan and the product, which anybody with a catalogue permission may open."""
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(
        slug="history-plan", cost_price=2_000_000, sale_price=3_800_000, promo_price=None
    )
    supplier, item = _make_supplier_and_item(
        key="sup_hist", product_id="o_hist", price="9.0000", usd_price="9.0000", fetched_at=now
    )
    link = supplier_watch.add_plan_link(plan.pk, item.pk)
    supplier_watch.verify_plan_link(link.pk, user=owner_user)
    link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=link.pk)
    supplier_watch.apply_supplier_price_approval(
        token=supplier_watch.build_approval_token(plan, link, usdt_rate_toman=290_000, at=now),
        user=owner_user,
        new_cost_price=Decimal(2_610_000),
        new_sale_price=Decimal(3_900_000),
        now=now,
    )
    pages = [
        reverse("admin:catalog_plan_history", args=[plan.pk]),
        reverse("admin:catalog_product_history", args=[plan.product_id]),
    ]
    private = ("sup_hist", "o_hist", "پیشنهاد مرجع", "نقل‌قول", "نرخ تتر")
    viewer = User.objects.create_user("viewer@example.test", "x", is_staff=True)
    looks = Permission.objects.filter(codename__in=["view_product", "view_plan"])

    def read(user: User) -> list[str]:
        client.force_login(user)
        return [client.get(url).content.decode() for url in pages]

    for body in read(owner_user):
        assert all(word in body for word in private), "positive control: the owner reads it all"
        assert "قیمت تأمین از" in body
    viewer.user_permissions.set(looks)
    for body in read(viewer):
        assert not [word for word in private if word in body]
        assert "قیمت تأمین از" not in body
        assert "قیمت فروش از" in body, "the rest of the entry is still there"
    # Whoever may change a plan has its cost on the form, and in its history too.
    viewer.user_permissions.add(Permission.objects.get(codename="change_plan"))
    for body in read(User.objects.get(pk=viewer.pk)):
        assert not [word for word in private if word in body]
        assert "قیمت تأمین از" in body
    # Only the page leaves them out.
    assert "sup_hist" in LogEntry.objects.filter(object_id=str(plan.pk)).first().change_message


@pytest.mark.django_db
def test_price_approval_staleness_freshness_cutoff_demotion_and_audit(owner_user: User) -> None:
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(
        slug="approve-plan",
        cost_price=2_000_000,
        sale_price=3_800_000,
        promo_price=2_500_000,
    )
    sup, item = _make_supplier_and_item(
        key="sup_ap",
        product_id="o_ap",
        price="9.0000",
        usd_price="9.0000",
        fetched_at=now - timedelta(minutes=44),
    )
    link = supplier_watch.add_plan_link(plan.pk, item.pk)
    link = supplier_watch.verify_plan_link(link.pk, user=owner_user)
    link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=link.pk)

    # 1. Quote aged past 45m freshness cutoff after form open -> rejected with quote_stale!
    token_44m = supplier_watch.build_approval_token(plan, link, usdt_rate_toman=290_000, at=now)
    with pytest.raises(supplier_watch.StaleApprovalError) as stale_exc:
        supplier_watch.apply_supplier_price_approval(
            token=token_44m,
            user=owner_user,
            new_cost_price=Decimal(2_610_000),
            new_sale_price=Decimal(3_900_000),
            promo_action="clear",
            now=now + timedelta(minutes=2),
        )
    assert stale_exc.value.code == "quote_stale"
    plan.refresh_from_db()
    assert plan.sale_price == Decimal(3_800_000)

    # Refresh timestamp to `now` for remaining checks.
    sup.fetched_at = now
    sup.save(update_fields=["fetched_at"])
    link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=link.pk)
    token = supplier_watch.build_approval_token(plan, link, usdt_rate_toman=290_000, at=now)

    # 2. Keeping an active promo_price (2,500,000) below new_cost_price (2,610,000) refused without confirm_loss!
    with pytest.raises(supplier_watch.ApprovalValidationError) as loss_exc:
        supplier_watch.apply_supplier_price_approval(
            token=token,
            user=owner_user,
            new_cost_price=Decimal(2_610_000),
            new_sale_price=Decimal(3_900_000),
            promo_action="keep",
            confirm_loss=False,
            now=now,
        )
    assert loss_exc.value.code == "loss_confirmation_required"

    # 3. Link demoted after form open -> rejected with link_demoted!
    _, item2 = _make_supplier_and_item(
        key="sup_ap2", product_id="o_ap2", price="8.5000", usd_price="8.5000"
    )
    link2 = supplier_watch.add_plan_link(plan.pk, item2.pk)
    supplier_watch.verify_plan_link(link2.pk, user=owner_user)
    supplier_watch.set_primary_link(link2.pk)  # link is now priority=2!
    with pytest.raises(supplier_watch.StaleApprovalError) as demote_exc:
        supplier_watch.apply_supplier_price_approval(
            token=token,
            user=owner_user,
            new_cost_price=Decimal(2_610_000),
            new_sale_price=Decimal(3_900_000),
            promo_action="clear",
            now=now,
        )
    assert demote_exc.value.code == "link_demoted"

    # Restore link as primary, test promise invalidation after form open -> rejected!
    supplier_watch.set_primary_link(link.pk)
    link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=link.pk)
    token_fresh = supplier_watch.build_approval_token(plan, link, usdt_rate_toman=290_000, at=now)
    plan.product.usage_notes = "- شرط جدید اضافه شد."
    plan.product.save(update_fields=["usage_notes"])
    with pytest.raises(supplier_watch.StaleApprovalError) as inv_exc:
        supplier_watch.apply_supplier_price_approval(
            token=token_fresh,
            user=owner_user,
            new_cost_price=Decimal(2_610_000),
            new_sale_price=Decimal(3_900_000),
            promo_action="clear",
            now=now,
        )
    assert inv_exc.value.code == "link_verification_invalidated"

    # Re-verify and approve cleanly -> updates Plan and writes LogEntry on BOTH Plan and Product!
    plan.refresh_from_db()
    supplier_watch.verify_plan_link(link.pk, user=owner_user)
    link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=link.pk)
    valid_token = supplier_watch.build_approval_token(plan, link, usdt_rate_toman=290_000, at=now)
    res = supplier_watch.apply_supplier_price_approval(
        token=valid_token,
        user=owner_user,
        new_cost_price=Decimal(2_610_000),
        new_sale_price=Decimal(3_950_000),
        promo_action="clear",
        now=now,
    )
    assert res.plan.cost_price == Decimal(2_610_000)
    assert res.plan.sale_price == Decimal(3_950_000)
    assert res.plan.promo_price is None
    assert res.plan.price_confirmed_at == now

    plan_logs = LogEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(Plan), object_id=str(plan.pk)
    )
    prod_logs = LogEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(Product), object_id=str(plan.product_id)
    )
    assert plan_logs.count() == 1 and prod_logs.count() == 1
    msg = plan_logs.first().change_message  # type: ignore[union-attr]
    assert "sup_ap" in msg and "o_ap" in msg and "$9.00" in msg and "۲۹۰,۰۰۰" in msg


@pytest.mark.django_db(transaction=True)
def test_price_approval_locks_block_concurrent_rate_and_quote_updates(owner_user: User) -> None:
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(slug="race-plan", cost_price=2_000_000, sale_price=3_800_000)
    _, item = _make_supplier_and_item(
        key="sup_race", product_id="o_race", price="8.0000", usd_price="8.0000", fetched_at=now
    )
    link = supplier_watch.add_plan_link(plan.pk, item.pk)
    supplier_watch.verify_plan_link(link.pk, user=owner_user)
    link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=link.pk)
    token = supplier_watch.build_approval_token(plan, link, usdt_rate_toman=290_000, at=now)

    in_before_save = threading.Event()
    allow_commit = threading.Event()
    rate_finished = threading.Event()

    def pause_hook() -> None:
        in_before_save.set()
        assert allow_commit.wait(timeout=5)

    def concurrent_rate_writer() -> None:
        close_old_connections()
        try:
            assert in_before_save.wait(timeout=5)
            supplier_feed.save_shared_usdt_rate(310_000)
            rate_finished.set()
        finally:
            connections.close_all()

    writer = threading.Thread(target=concurrent_rate_writer)
    writer.start()
    try:
        # While approval holds locks 1 -> 2 -> 4 -> 5 -> 6 -> 7 before save, rate edit MUST block.
        def release_soon() -> None:
            assert in_before_save.wait(timeout=5)
            # Confirm rate writer is blocked while approval holds locks.
            assert not rate_finished.wait(timeout=0.25)
            allow_commit.set()

        releaser = threading.Thread(target=release_soon)
        releaser.start()
        res = supplier_watch.apply_supplier_price_approval(
            token=token,
            user=owner_user,
            new_cost_price=Decimal(2_320_000),
            new_sale_price=Decimal(3_900_000),
            now=now,
            before_save_hook=pause_hook,
        )
        releaser.join(timeout=5)
    finally:
        allow_commit.set()
        writer.join(timeout=5)

    assert res.estimated_cost == 2_320_000  # Approved against locked 290,000 rate
    assert rate_finished.is_set()
    assert supplier_feed.get_shared_usdt_rate() == 310_000


@pytest.mark.django_db
def test_alert_transitions_multi_supplier_dedupe_and_non_refresh_triggers(
    owner_user: User, settings: Any
) -> None:
    settings.TELEGRAM_BOT_TOKEN = "123456:AAEtesttoken1234567890"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = -1001234567890
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    supplier_watch.save_watch_settings(
        watch_enabled=True,
        watch_interval_minutes=15,
        hike_threshold_percent=3,
        drop_threshold_percent=5,
    )

    plan = _make_plan(
        slug="alert-plan",
        cost_price=2_000_000,
        sale_price=3_500_000,
        promo_price=2_950_000,
        promo_starts_at=now + timedelta(minutes=10),
    )
    sup_a, item_a = _make_supplier_and_item(
        key="sup_al_a", product_id="oa1", price="10.0000", usd_price="10.0000", fetched_at=now
    )
    sup_b, item_b = _make_supplier_and_item(
        key="sup_al_b", product_id="ob1", price="10.0000", usd_price="10.0000", fetched_at=now
    )
    lnk_a = supplier_watch.add_plan_link(plan.pk, item_a.pk)
    lnk_b = supplier_watch.add_plan_link(plan.pk, item_b.pk)
    supplier_watch.verify_plan_link(lnk_a.pk, user=owner_user)
    supplier_watch.verify_plan_link(lnk_b.pk, user=owner_user)
    SupplierAlert.objects.all().delete()

    # 1. Cumulative price move: +2% (no alert), then another +2% (= +4% >= 3%) -> ONE ringing hike!
    item_a.price_amount = Decimal("10.2000")
    item_a.usd_equivalent_price = Decimal("10.2000")
    item_a.save(update_fields=["price_amount", "usd_equivalent_price"])
    assert (
        supplier_watch.evaluate_supplier_after_refresh(
            sup_a, catalog_succeeded=True, error_code="", refresh_job=None, finished=now
        )
        == 0
    )
    item_a.price_amount = Decimal("10.4000")
    item_a.usd_equivalent_price = Decimal("10.4000")
    item_a.save(update_fields=["price_amount", "usd_equivalent_price"])
    assert (
        supplier_watch.evaluate_supplier_after_refresh(
            sup_a, catalog_succeeded=True, error_code="", refresh_job=None, finished=now
        )
        == 1
    )
    hike_alert = SupplierAlert.objects.get(kind=SupplierAlert.Kind.PRICE_HIKE)
    assert hike_alert.silent is False

    # 2. Scheduled promo crosses promo_starts_at (2,950,000 < 10.40 * 290,000 = 3,016,000) WITH ZERO REFRESH!
    created = supplier_watch.evaluate_periodic_watch_conditions(now=now + timedelta(minutes=11))
    assert created == 1
    assert SupplierAlert.objects.filter(kind=SupplierAlert.Kind.BELOW_COST).count() == 1

    # 3. FX edit pushes even sale_price below cost after promo cleared -> triggers immediately!
    plan.promo_price = None
    plan.promo_starts_at = None
    plan.save(update_fields=["promo_price", "promo_starts_at"])
    supplier_watch.evaluate_periodic_watch_conditions(
        now=now + timedelta(minutes=12)
    )  # back to healthy
    SupplierAlert.objects.filter(kind=SupplierAlert.Kind.BELOW_COST).delete()
    supplier_feed.save_shared_usdt_rate(360_000)  # 10.40 * 360,000 = 3,744,000 > 3,500,000
    assert SupplierAlert.objects.filter(kind=SupplierAlert.Kind.BELOW_COST).count() == 1

    # 4. Two suppliers refreshing the SAME Plan in primary-OOS + backup-ready emit ONE supply episode alert!
    SupplierAlert.objects.all().delete()
    item_a.stock_status = "out_of_stock"
    item_a.available = 0
    item_a.save(update_fields=["stock_status", "available"])
    c1 = supplier_watch.evaluate_supplier_after_refresh(
        sup_a,
        catalog_succeeded=True,
        error_code="",
        refresh_job=None,
        finished=now + timedelta(minutes=13),
    )
    c2 = supplier_watch.evaluate_supplier_after_refresh(
        sup_b,
        catalog_succeeded=True,
        error_code="",
        refresh_job=None,
        finished=now + timedelta(minutes=14),
    )
    assert c1 == 1 and c2 == 0
    assert (
        SupplierAlert.objects.filter(kind=SupplierAlert.Kind.PRIMARY_UNUSABLE_BACKUP_READY).count()
        == 1
    )

    # 5. Stale feed (>45m) triggers supplier_stale without any refresh!
    SupplierAlert.objects.all().delete()
    sup_b.fetched_at = now - timedelta(minutes=50)
    sup_b.save(update_fields=["fetched_at"])
    supplier_watch.evaluate_periodic_watch_conditions(now=now)
    assert (
        SupplierAlert.objects.filter(kind=SupplierAlert.Kind.SUPPLIER_STALE, supplier=sup_b).count()
        == 1
    )

    # 6. Two consecutive catalog failures emit ONE supplier_unverified; recovery emits silent supplier_recovered.
    SupplierAlert.objects.all().delete()
    sup_a.last_error_code = "timeout"
    sup_a.save(update_fields=["last_error_code"])
    supplier_watch.evaluate_supplier_after_refresh(
        sup_a, catalog_succeeded=False, error_code="timeout", refresh_job=None, finished=now
    )
    assert SupplierAlert.objects.filter(kind=SupplierAlert.Kind.SUPPLIER_UNVERIFIED).count() == 0
    supplier_watch.evaluate_supplier_after_refresh(
        sup_a,
        catalog_succeeded=False,
        error_code="timeout",
        refresh_job=None,
        finished=now + timedelta(minutes=15),
    )
    assert SupplierAlert.objects.filter(kind=SupplierAlert.Kind.SUPPLIER_UNVERIFIED).count() == 1
    # 3rd consecutive failure does NOT re-alert.
    supplier_watch.evaluate_supplier_after_refresh(
        sup_a,
        catalog_succeeded=False,
        error_code="timeout",
        refresh_job=None,
        finished=now + timedelta(minutes=30),
    )
    assert SupplierAlert.objects.filter(kind=SupplierAlert.Kind.SUPPLIER_UNVERIFIED).count() == 1
    # Next catalog success emits one silent recovery.
    sup_a.last_error_code = ""
    sup_a.fetched_at = now + timedelta(minutes=45)
    sup_a.save(update_fields=["last_error_code", "fetched_at"])
    supplier_watch.evaluate_supplier_after_refresh(
        sup_a,
        catalog_succeeded=True,
        error_code="",
        refresh_job=None,
        finished=now + timedelta(minutes=45),
    )
    rec = SupplierAlert.objects.get(kind=SupplierAlert.Kind.SUPPLIER_RECOVERED)
    assert rec.silent is True


@pytest.mark.django_db(transaction=True)
def test_telegram_delivery_concurrency_attempt_token_fencing_and_ambiguous_retry(
    monkeypatch: Any, settings: Any
) -> None:
    settings.TELEGRAM_BOT_TOKEN = "123456:AAEtesttoken1234567890"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = -100999888777
    now = timezone.now()
    sup, _ = _make_supplier_and_item(key="sup_tg", product_id="otg")

    # 1. Concurrent workers cannot claim the same due PENDING alert.
    alert = SupplierAlert.objects.create(
        dedupe_key="tg-concurrent-1",
        kind=SupplierAlert.Kind.ALL_SUPPLY_OOS,
        severity=SupplierAlert.Severity.URGENT,
        silent=False,
        supplier=sup,
        title="همه‌ی تأمین‌کننده‌ها ناموجود",
        body_html="<b>تست هم‌زمانی</b>",
        status=SupplierAlert.Status.PENDING,
        next_attempt_at=now,
    )
    calls: list[tuple[int, str, bool]] = []
    call_lock = threading.Lock()
    barrier = threading.Barrier(2)

    def fake_send(chat_id: int, text: str, **kwargs: Any) -> dict[str, Any]:
        with call_lock:
            calls.append((chat_id, text, bool(kwargs.get("disable_notification"))))
        return {"message_id": 101}

    monkeypatch.setattr(telegram, "send_message", fake_send)

    def worker_run() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            supplier_watch.deliver_due_supplier_alerts(now=now)
        finally:
            connections.close_all()

    t1 = threading.Thread(target=worker_run)
    t2 = threading.Thread(target=worker_run)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    alert.refresh_from_db()
    assert len(calls) == 1
    assert alert.status == SupplierAlert.Status.SENT
    assert alert.telegram_message_id == 101

    # 2. Reclaimed lease cannot be overwritten by a late worker, and retry includes resend prefix!
    alert2 = SupplierAlert.objects.create(
        dedupe_key="tg-reclaim-2",
        kind=SupplierAlert.Kind.BELOW_COST,
        severity=SupplierAlert.Severity.URGENT,
        silent=False,
        supplier=sup,
        title="فروش زیر هزینه",
        body_html="<b>متن اصلی هشدار</b>",
        status=SupplierAlert.Status.PENDING,
        next_attempt_at=now,
    )
    sent_texts: list[str] = []

    def reclaim_during_worker_a(claimed_id: int, token_a: str) -> None:
        # Simulate Worker A stalling past its 30s lease, reconcile reclaiming it, and Worker B completing SENT.
        SupplierAlert.objects.filter(pk=claimed_id).update(lease_until=now - timedelta(seconds=1))
        recovered = supplier_watch.reconcile_stalled_alerts(now=now)
        assert recovered == 1
        reclaimed = SupplierAlert.objects.get(pk=claimed_id)
        assert reclaimed.delivery_uncertain is True
        assert reclaimed.status == SupplierAlert.Status.PENDING

        # Fast-forward next_attempt_at so Worker B claims T2 and delivers with resend prefix!
        SupplierAlert.objects.filter(pk=claimed_id).update(next_attempt_at=now)
        monkeypatch.setattr(
            telegram,
            "send_message",
            lambda _cid, txt, **_kw: (sent_texts.append(txt), {"message_id": 202})[1],
        )
        assert supplier_watch.deliver_due_supplier_alerts(now=now) == 1

        # Now restore a failing fake_send for late Worker A's Phase 2 completion.
        def fail_send(*_a: Any, **_k: Any) -> Any:
            raise telegram.TelegramError(502, uncertain=True)

        monkeypatch.setattr(telegram, "send_message", fail_send)

    supplier_watch.deliver_due_supplier_alerts(now=now, after_claim_hook=reclaim_during_worker_a)
    alert2.refresh_from_db()
    assert alert2.status == SupplierAlert.Status.SENT
    assert alert2.telegram_message_id == 202
    assert len(sent_texts) == 1
    assert supplier_watch.RESEND_PREFIX_HTML in sent_texts[0]

    # 3. Permanent 403 fast-fails; manual retry resets retry_attempts while preserving total_attempts.
    alert3 = SupplierAlert.objects.create(
        dedupe_key="tg-403-3",
        kind=SupplierAlert.Kind.PRICE_HIKE,
        severity=SupplierAlert.Severity.URGENT,
        silent=False,
        supplier=sup,
        title="افزایش قیمت",
        body_html="<b>تست ۴۰۳</b>",
        status=SupplierAlert.Status.PENDING,
        next_attempt_at=now,
    )

    def reject_403(*_a: Any, **_k: Any) -> Any:
        raise telegram.TelegramError(403, uncertain=False)

    monkeypatch.setattr(telegram, "send_message", reject_403)
    supplier_watch.deliver_due_supplier_alerts(now=now)
    alert3.refresh_from_db()
    assert alert3.status == SupplierAlert.Status.FAILED
    assert alert3.retry_attempts == 1 and alert3.total_attempts == 1

    monkeypatch.setattr(telegram, "send_message", lambda *_a, **_k: {"message_id": 303})
    supplier_watch.manual_retry_alert(alert3.pk)
    alert3.refresh_from_db()
    assert alert3.retry_attempts == 0 and alert3.total_attempts == 1
    supplier_watch.deliver_due_supplier_alerts(now=timezone.now())
    alert3.refresh_from_db()
    assert alert3.status == SupplierAlert.Status.SENT
    assert alert3.total_attempts == 2 and alert3.telegram_message_id == 303


@pytest.mark.django_db
def test_pause_cancels_queued_scheduled_jobs_and_keeps_draining_pending_alerts(
    monkeypatch: Any, settings: Any
) -> None:
    settings.TELEGRAM_BOT_TOKEN = "123456:AAEtesttoken1234567890"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = -100999888777
    settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/v1/products"
    settings.SUPPLIER_API_KEY = "secret-test-key"
    settings.SUPPLIER_CONNECTIONS = {}
    monkeypatch.setattr(
        "apps.catalog.supplier_queue.execute_supplier_refresh_job", lambda _jid: None
    )

    plan = _make_plan(slug="pause-plan")
    sup, item = _make_supplier_and_item(
        key="primary",
        product_id="op1",
        fetched_at=timezone.now() - timedelta(minutes=20),
    )
    sup.last_attempted_at = timezone.now() - timedelta(minutes=20)
    sup.save(update_fields=["last_attempted_at"])
    supplier_watch.add_plan_link(plan.pk, item.pk)

    # Default watch_enabled is False -> scheduler enqueues nothing!
    assert supplier_watch.get_watch_settings().watch_enabled is False
    assert supplier_watch.enqueue_due_linked_refreshes() == []

    # Turn watch on -> scheduler queues one scheduled job.
    supplier_watch.save_watch_settings(
        watch_enabled=True,
        watch_interval_minutes=15,
        hike_threshold_percent=3,
        drop_threshold_percent=5,
    )
    queued = supplier_watch.enqueue_due_linked_refreshes()
    assert len(queued) == 1
    job = queued[0]
    assert job.trigger == SupplierRefreshJob.Trigger.SCHEDULED

    # Now operator pauses watch BEFORE worker claims the queued job -> cancelled with zero HTTP calls!
    supplier_watch.save_watch_settings(
        watch_enabled=False,
        watch_interval_minutes=15,
        hike_threshold_percent=3,
        drop_threshold_percent=5,
    )
    fetch_called = False

    def forbidden_fetch(*_a: Any, **_k: Any) -> Any:
        nonlocal fetch_called
        fetch_called = True
        raise AssertionError("Paused scheduled job must not fetch upstream")

    monkeypatch.setattr(supplier_feed, "_fetch_catalog_and_balance", forbidden_fetch)
    assert supplier_feed.run_supplier_refresh_job(job.pk) is None
    assert fetch_called is False
    job.refresh_from_db()
    sup.refresh_from_db()
    assert job.status == SupplierRefreshJob.Status.FAILED
    assert job.error_code == "watch_paused"
    assert sup.last_error_code == ""
    assert sup.consecutive_failures == 0
    assert sup.refresh_token == ""

    # Meanwhile, an already-pending SupplierAlert still delivers while paused!
    pending_alert = SupplierAlert.objects.create(
        dedupe_key="drain-while-paused",
        kind=SupplierAlert.Kind.ALL_SUPPLY_OOS,
        severity=SupplierAlert.Severity.URGENT,
        silent=False,
        supplier=sup,
        title="تست ارسال در زمان توقف پایش",
        body_html="<b>هشدار قبلی</b>",
        status=SupplierAlert.Status.PENDING,
        next_attempt_at=timezone.now(),
    )
    monkeypatch.setattr(telegram, "send_message", lambda *_a, **_k: {"message_id": 404})
    assert supplier_watch.deliver_due_supplier_alerts() == 1
    pending_alert.refresh_from_db()
    assert pending_alert.status == SupplierAlert.Status.SENT


@pytest.mark.django_db
def test_a_number_of_thousands_of_digits_is_refused_and_breaks_nothing(
    client: Any, owner_user: User
) -> None:
    # Python raises on such a number, which used to reach the operator as a broken page.
    endless = "9" * 5000
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(slug="endless")
    _, item = _make_supplier_and_item()
    link = supplier_watch.add_plan_link(plan.pk, item.pk)
    supplier_watch.verify_plan_link(link.pk, user=owner_user)
    client.force_login(owner_user)
    plan_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk})
    for name in ("ref_link", "linked"):
        assert client.get(plan_url, {name: endless}).status_code == 200
    page = client.get(plan_url)
    # The supplier's id only chooses which one a refused page shows again, so an endless one
    # does not stop a right price. The same form is refused when the price itself is endless.
    form = {
        "approval_token": page.context["approval_token"],
        "ref_link_id": endless,
        "new_cost_price": "1977800",
        "new_sale_price": "3850000",
        "promo_action": "keep",
    }
    approve = page.context["approve_url"]
    refused = client.post(approve, {**form, "new_cost_price": endless})
    assert refused.status_code == 400
    assert refused.context["approval_error"] == "مبلغ را به تومان و بدون اعشار وارد کنید."
    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (2_000_000, 3_800_000)
    assert client.post(approve, form).status_code == 302
    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (1_977_800, 3_850_000)
    settings_url = reverse("admin:catalog_product_supplier_watch_settings")
    interval = supplier_watch.get_watch_settings().watch_interval_minutes
    # The other two boxes are right, so the endless number is the only reason to refuse.
    answer = client.post(
        settings_url,
        {
            "watch_interval_minutes": endless,
            "price_alert_threshold_percent": "10",
            "price_drop_alert_threshold_percent": "10",
        },
    )
    assert answer.status_code == 400
    assert supplier_watch.get_watch_settings().watch_interval_minutes == interval


@pytest.mark.django_db
def test_permissions_privacy_headers_and_constant_query_count(
    client: Any, owner_user: User, staff_user: User
) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    plans = [_make_plan(slug=f"q-plan-{i}") for i in range(5)]
    for idx, p in enumerate(plans):
        _, it = _make_supplier_and_item(key=f"q_sup_{idx}", product_id=f"qo_{idx}")
        lnk = supplier_watch.add_plan_link(p.pk, it.pk)
        supplier_watch.verify_plan_link(lnk.pk, user=owner_user)

    watch_url = reverse("admin:catalog_product_supplier_watch")
    plan_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plans[0].pk})

    # Non-superuser staff gets 403 on both screens and POST endpoints.
    client.force_login(staff_user)
    assert client.get(watch_url).status_code == 403
    assert client.get(plan_url).status_code == 403
    assert client.post(reverse("admin:catalog_product_supplier_watch_settings")).status_code == 403

    # Owner gets 200 + private, no-store, and query count stays constant between 1 and 5 linked plans!
    client.force_login(owner_user)
    resp = client.get(watch_url)
    assert resp.status_code == 200
    assert "no-store" in resp["Cache-Control"] and "private" in resp["Cache-Control"]

    with CaptureQueriesContext(connection) as five_plan_queries:
        assert client.get(watch_url).status_code == 200
    with CaptureQueriesContext(connection) as five_home_queries:
        assert client.get(reverse("admin:index")).status_code == 200
    p6 = _make_plan(slug="q-plan-extra")
    _, it6 = _make_supplier_and_item(key="q_sup_extra", product_id="qo_extra")
    lnk6 = supplier_watch.add_plan_link(p6.pk, it6.pk)
    supplier_watch.verify_plan_link(lnk6.pk, user=owner_user)
    with CaptureQueriesContext(connection) as six_plan_queries:
        assert client.get(watch_url).status_code == 200
    with CaptureQueriesContext(connection) as six_home_queries:
        assert client.get(reverse("admin:index")).status_code == 200
    assert len(six_plan_queries) == len(five_plan_queries)
    assert len(six_home_queries) == len(five_home_queries)


@pytest.mark.django_db(transaction=True)
def test_concurrent_approval_refresh_fx_and_checkout_deadlock_free(
    owner_user: User, settings: Any
) -> None:
    settings.FIELD_ENCRYPTION_KEY = Fernet.generate_key().decode()
    settings.FIELD_ENCRYPTION_KEY_FALLBACKS = []
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    buyers = [User.objects.create_user(email=f"buyer-watch-{i}@gmail.com") for i in range(4)]
    plan = _make_plan(slug="deadlock-plan", cost_price=2_000_000, sale_price=4_200_000)
    sup, item = _make_supplier_and_item(
        key="sup_dl", product_id="o_dl", price="7.0000", usd_price="7.0000", fetched_at=now
    )
    link = supplier_watch.add_plan_link(plan.pk, item.pk)
    supplier_watch.verify_plan_link(link.pk, user=owner_user)

    errors: list[BaseException] = []
    err_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def record_exc(exc: BaseException) -> None:
        if isinstance(exc, supplier_watch.WatchServiceError):
            return
        with err_lock:
            errors.append(exc)

    def worker_approval() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            for step in range(4):
                cur_plan = Plan.objects.select_related("product").get(pk=plan.pk)
                cur_link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(
                    pk=link.pk
                )
                rate = supplier_feed.get_shared_usdt_rate() or 290_000
                tok = supplier_watch.build_approval_token(
                    cur_plan, cur_link, usdt_rate_toman=rate, at=timezone.now()
                )
                try:
                    supplier_watch.apply_supplier_price_approval(
                        token=tok,
                        user=owner_user,
                        new_cost_price=Decimal(2_100_000 + step * 10_000),
                        new_sale_price=Decimal(4_200_000 + step * 10_000),
                    )
                except BaseException as exc:  # noqa: BLE001
                    record_exc(exc)
        finally:
            connections.close_all()

    def worker_fx() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            for rate in (292_000, 295_000, 291_000, 290_000):
                try:
                    supplier_feed.save_shared_usdt_rate(rate)
                except BaseException as exc:  # noqa: BLE001
                    record_exc(exc)
        finally:
            connections.close_all()

    def worker_refresh_eval() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            for _ in range(4):
                try:
                    with transaction.atomic():
                        locked_sup = SupplierSnapshot.objects.select_for_update().get(pk=sup.pk)
                        supplier_watch.evaluate_supplier_after_refresh(
                            locked_sup,
                            catalog_succeeded=True,
                            error_code="",
                            refresh_job=None,
                            finished=timezone.now(),
                        )
                except BaseException as exc:  # noqa: BLE001
                    record_exc(exc)
        finally:
            connections.close_all()

    def worker_checkout() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            for idx, buyer in enumerate(buyers):
                try:
                    cur_plan = Plan.objects.get(pk=plan.pk)
                    order_services.place_order(
                        user=buyer,
                        lines=[OrderLine(plan=cur_plan, quantity=1)],
                        email=f"buyer-watch-{idx}@gmail.com",
                    )
                except BaseException as exc:  # noqa: BLE001
                    record_exc(exc)
        finally:
            connections.close_all()

    threads = [
        threading.Thread(target=worker_approval),
        threading.Thread(target=worker_fx),
        threading.Thread(target=worker_refresh_eval),
        threading.Thread(target=worker_checkout),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert errors == []


@pytest.mark.django_db(transaction=True)
def test_concurrent_two_supplier_refreshes_same_plan_deadlock_free(
    owner_user: User, monkeypatch: Any
) -> None:
    """Concurrent refreshes of Primary B and Backup A for the same Plan never deadlock on alert FK."""
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(slug="two-sup-dl-plan", cost_price=2_000_000, sale_price=3_800_000)
    sup_b, item_b = _make_supplier_and_item(
        key="sup_dl2_b",
        product_id="ob2",
        price="8.0000",
        usd_price="8.0000",
        stock_status="out_of_stock",
        available=0,
        fetched_at=now,
    )
    sup_a, item_a = _make_supplier_and_item(
        key="sup_dl2_a",
        product_id="oa2",
        price="8.5000",
        usd_price="8.5000",
        stock_status="in_stock",
        available=3,
        fetched_at=now,
    )
    lnk_b = supplier_watch.add_plan_link(plan.pk, item_b.pk)
    lnk_a = supplier_watch.add_plan_link(plan.pk, item_a.pk)
    supplier_watch.verify_plan_link(lnk_b.pk, user=owner_user)
    supplier_watch.verify_plan_link(lnk_a.pk, user=owner_user)
    SupplierAlert.objects.all().delete()

    tok_a, tok_b = uuid.uuid4().hex, uuid.uuid4().hex
    SupplierSnapshot.objects.filter(pk=sup_a.pk).update(
        refresh_token=tok_a, refresh_expires_at=now + timedelta(seconds=120)
    )
    SupplierSnapshot.objects.filter(pk=sup_b.pk).update(
        refresh_token=tok_b, refresh_expires_at=now + timedelta(seconds=120)
    )

    cat_a = AdapterCatalogResult(
        items=[
            NormalizedSupplierItem(
                product_id="oa2",
                source_index=0,
                name=item_a.name,
                description=item_a.description,
                product_type="account",
                price_amount="8.5000",
                price_currency="USD",
                usd_equivalent_price="8.5000",
                stock_status="out_of_stock",
                available=0,
                sold=10,
            )
        ],
        currency="USD",
        source_lang="en",
        catalog_mode="full",
        is_complete=True,
    )
    cat_b = AdapterCatalogResult(
        items=[
            NormalizedSupplierItem(
                product_id="ob2",
                source_index=0,
                name=item_b.name,
                description=item_b.description,
                product_type="account",
                price_amount="8.0000",
                price_currency="USD",
                usd_equivalent_price="8.0000",
                stock_status="out_of_stock",
                available=0,
                sold=10,
            )
        ],
        currency="USD",
        source_lang="en",
        catalog_mode="full",
        is_complete=True,
    )

    orig_record_alert = supplier_watch._record_alert
    orig_eval_after = supplier_watch.evaluate_supplier_after_refresh
    b_locked_snap = threading.Event()
    a_locked_product = threading.Event()

    def wrapped_eval_after(supplier: SupplierSnapshot, **kwargs: Any) -> int:
        if supplier.pk == sup_b.pk:
            b_locked_snap.set()
            assert a_locked_product.wait(timeout=5)
        return orig_eval_after(supplier, **kwargs)

    def wrapped_record_alert(**kwargs: Any) -> Any:
        a_locked_product.set()
        assert b_locked_snap.wait(timeout=5)
        return orig_record_alert(**kwargs)

    monkeypatch.setattr(supplier_watch, "evaluate_supplier_after_refresh", wrapped_eval_after)
    monkeypatch.setattr(supplier_watch, "_record_alert", wrapped_record_alert)

    errors: list[BaseException] = []
    err_lock = threading.Lock()

    def run_pub(key: str, token: str, cat: AdapterCatalogResult) -> None:
        close_old_connections()
        try:
            supplier_feed._publish_refresh_result_under_lock(
                key=key,
                claim_token=token,
                catalog_result=cat,
                balance_result=None,
                err_code="",
                retry_wait=None,
                wallet_error_code="",
                allow_drop=True,
                confirm_drop_token=None,
                job_id=None,
            )
        except BaseException as exc:  # noqa: BLE001
            with err_lock:
                errors.append(exc)
        finally:
            connections.close_all()

    t_a = threading.Thread(target=run_pub, args=(sup_a.key, tok_a, cat_a))
    t_b = threading.Thread(target=run_pub, args=(sup_b.key, tok_b, cat_b))
    t_a.start()
    t_b.start()
    t_a.join(timeout=15)
    t_b.join(timeout=15)

    assert errors == []
    assert SupplierAlert.objects.filter(kind=SupplierAlert.Kind.ALL_SUPPLY_OOS).count() == 1
    assert (
        PlanWatchState.objects.get(plan=plan).supply_state
        == PlanWatchState.SupplyState.ALL_SUPPLY_OOS
    )


@pytest.mark.django_db
def test_price_approval_reads_clock_after_acquiring_locks(
    owner_user: User, monkeypatch: Any
) -> None:
    """Freshness cutoff, promo boundaries, and price_confirmed_at use the post-lock clock."""
    t0 = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)

    # 1. Quote ages from 44m to 46m (> 45m cutoff) while waiting on locks -> refused.
    plan_stale = _make_plan(slug="clk-stale", cost_price=2_000_000, sale_price=3_800_000)
    _, item_stale = _make_supplier_and_item(
        key="sup_clk1",
        product_id="oclk1",
        price="8.0000",
        usd_price="8.0000",
        fetched_at=t0 - timedelta(minutes=44),
    )
    lnk_stale = supplier_watch.add_plan_link(plan_stale.pk, item_stale.pk)
    supplier_watch.verify_plan_link(lnk_stale.pk, user=owner_user)
    lnk_stale = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(
        pk=lnk_stale.pk
    )
    tok_stale = supplier_watch.build_approval_token(
        plan_stale, lnk_stale, usdt_rate_toman=290_000, at=t0
    )

    clock = [t0]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    orig_lock_settings = supplier_feed._get_or_create_locked_settings

    def advance_by(delta: timedelta) -> Any:
        def _hook() -> Any:
            row = orig_lock_settings()
            clock[0] = t0 + delta
            return row

        return _hook

    monkeypatch.setattr(
        supplier_feed, "_get_or_create_locked_settings", advance_by(timedelta(minutes=2))
    )
    with pytest.raises(supplier_watch.StaleApprovalError) as exc_stale:
        supplier_watch.apply_supplier_price_approval(
            token=tok_stale,
            user=owner_user,
            new_cost_price=Decimal(2_320_000),
            new_sale_price=Decimal(3_900_000),
        )
    assert exc_stale.value.code == "quote_stale"
    plan_stale.refresh_from_db()
    assert plan_stale.sale_price == Decimal(3_800_000)

    # 2. Scheduled promotion starts while waiting on locks -> refused as plan_changed.
    clock[0] = t0
    plan_promo = _make_plan(
        slug="clk-promo",
        cost_price=2_000_000,
        sale_price=3_800_000,
        promo_price=2_100_000,
        promo_starts_at=t0 + timedelta(minutes=1),
    )
    _, item_promo = _make_supplier_and_item(
        key="sup_clk2",
        product_id="oclk2",
        price="8.0000",
        usd_price="8.0000",
        fetched_at=t0 - timedelta(minutes=5),
    )
    lnk_promo = supplier_watch.add_plan_link(plan_promo.pk, item_promo.pk)
    supplier_watch.verify_plan_link(lnk_promo.pk, user=owner_user)
    lnk_promo = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(
        pk=lnk_promo.pk
    )
    tok_promo = supplier_watch.build_approval_token(
        plan_promo, lnk_promo, usdt_rate_toman=290_000, at=t0
    )
    monkeypatch.setattr(
        supplier_feed, "_get_or_create_locked_settings", advance_by(timedelta(minutes=2))
    )
    with pytest.raises(supplier_watch.StaleApprovalError) as exc_promo:
        supplier_watch.apply_supplier_price_approval(
            token=tok_promo,
            user=owner_user,
            new_cost_price=Decimal(2_320_000),
            new_sale_price=Decimal(3_900_000),
        )
    assert exc_promo.value.code == "plan_changed"
    plan_promo.refresh_from_db()
    assert plan_promo.sale_price == Decimal(3_800_000)

    # 3. Nearby valid case: wait is 30s (quote still 44m30s <= 45m, promo inactive) -> succeeds.
    clock[0] = t0
    monkeypatch.setattr(
        supplier_feed, "_get_or_create_locked_settings", advance_by(timedelta(seconds=30))
    )
    res = supplier_watch.apply_supplier_price_approval(
        token=tok_stale,
        user=owner_user,
        new_cost_price=Decimal(2_320_000),
        new_sale_price=Decimal(3_900_000),
    )
    assert res.plan.sale_price == Decimal(3_900_000)
    assert res.plan.price_confirmed_at == t0 + timedelta(seconds=30)


@pytest.mark.django_db
def test_verification_rejects_stale_offer_or_promise_fingerprints_on_submit(
    client: Any, owner_user: User
) -> None:
    """Verification binds reviewed offer and promise fingerprints and rejects mid-review edits."""
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(slug="ver-race-plan")
    _, item = _make_supplier_and_item(
        key="sup_vr2",
        product_id="ovr2",
        description="Full 28-day warranty including Codex.",
    )
    lnk = supplier_watch.add_plan_link(plan.pk, item.pk)
    client.force_login(owner_user)

    plan_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk})
    verify_url = reverse(
        "admin:catalog_product_supplier_watch_link_verify", kwargs={"link_id": lnk.pk}
    )

    def read_fps() -> tuple[str, str]:
        resp = client.get(plan_url)
        assert resp.status_code == 200
        body = resp.content.decode()
        m_offer = re.search(r'name="expected_offer_fingerprint"\s+value="([0-9a-f]{64})"', body)
        m_prom = re.search(r'name="expected_promise_fingerprint"\s+value="([0-9a-f]{64})"', body)
        assert m_offer is not None and m_prom is not None
        return m_offer.group(1), m_prom.group(1)

    offer_fp1, prom_fp1 = read_fps()

    # 1. Supplier warranty fine print changes after page load -> POST with old hash is refused.
    item.description = "28-day warranty only for account death; Codex excluded."
    item.save(update_fields=["description"])
    client.post(
        verify_url,
        {
            "verification_note": "checked",
            "expected_offer_fingerprint": offer_fp1,
            "expected_promise_fingerprint": prom_fp1,
        },
    )
    lnk.refresh_from_db()
    assert lnk.verified_at is None

    # 2. Reload gets updated offer hash; now shop promise changes before submit -> refused.
    offer_fp2, prom_fp2 = read_fps()
    assert offer_fp2 != offer_fp1
    plan.product.refund_note = "تعویض تا پایان دوره برای همه‌ی خطاها."
    plan.product.save(update_fields=["refund_note"])
    client.post(
        verify_url,
        {
            "verification_note": "checked",
            "expected_offer_fingerprint": offer_fp2,
            "expected_promise_fingerprint": prom_fp2,
        },
    )
    lnk.refresh_from_db()
    assert lnk.verified_at is None

    # 3. Missing fingerprint fields are also rejected.
    client.post(verify_url, {"verification_note": "checked"})
    lnk.refresh_from_db()
    assert lnk.verified_at is None

    # 4. Nearby valid case: fresh reload with matching fingerprints succeeds.
    offer_fp3, prom_fp3 = read_fps()
    assert prom_fp3 != prom_fp2
    client.post(
        verify_url,
        {
            "verification_note": "reviewed updated terms",
            "expected_offer_fingerprint": offer_fp3,
            "expected_promise_fingerprint": prom_fp3,
        },
    )
    lnk.refresh_from_db()
    assert lnk.verified_at is not None
    assert lnk.verified_offer_fingerprint == offer_fp3
    assert lnk.verified_promise_fingerprint == prom_fp3


@pytest.mark.django_db
def test_ready_account_offer_refused_for_personal_activation_while_valid_cases_pass(
    owner_user: User,
) -> None:
    """Ready-account offers cannot verify for ON_CUSTOMER_ACCOUNT plans; adjacent valid cases pass."""
    now = timezone.now()
    personal_plan = _make_plan(
        slug="personal-act-plan",
        delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT,
        input_type=Plan.InputType.EMAIL,
    )
    _, ready_item = _make_supplier_and_item(
        key="sup_d4_ready",
        product_id="od4_ready",
        product_type="account",
        purchase_requirements={},
        fetched_at=now,
    )
    ready_link = supplier_watch.add_plan_link(personal_plan.pk, ready_item.pk)
    with pytest.raises(supplier_watch.WatchServiceError) as exc:
        supplier_watch.verify_plan_link(ready_link.pk, user=owner_user)
    assert exc.value.code == "incompatible_delivery"
    ready_link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(
        pk=ready_link.pk
    )
    ev = supplier_watch.evaluate_link_usability(
        ready_link, personal_plan, watch_interval_minutes=15, now=now
    )
    assert ev.usable is False
    assert "incompatible_delivery" in ev.reasons

    # Nearby valid case 1: upgrade_account offer on ON_CUSTOMER_ACCOUNT plan succeeds.
    _, upgrade_item = _make_supplier_and_item(
        key="sup_d4_upg",
        product_id="od4_upg",
        product_type="upgrade_account",
        purchase_requirements={"customer_email": True},
        fetched_at=now,
    )
    upg_link = supplier_watch.add_plan_link(personal_plan.pk, upgrade_item.pk)
    supplier_watch.verify_plan_link(upg_link.pk, user=owner_user)
    upg_link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(
        pk=upg_link.pk
    )
    assert (
        supplier_watch.evaluate_link_usability(
            upg_link, personal_plan, watch_interval_minutes=15, now=now
        ).usable
        is True
    )

    # Nearby valid case 2: ready-account offer on READY_ACCOUNT plan succeeds.
    ready_plan = _make_plan(
        slug="ready-acct-plan",
        delivery_type=Product.DeliveryType.READY_ACCOUNT,
        input_type=Plan.InputType.NONE,
    )
    valid_ready_link = supplier_watch.add_plan_link(ready_plan.pk, ready_item.pk)
    supplier_watch.verify_plan_link(valid_ready_link.pk, user=owner_user)
    valid_ready_link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(
        pk=valid_ready_link.pk
    )
    assert (
        supplier_watch.evaluate_link_usability(
            valid_ready_link, ready_plan, watch_interval_minutes=15, now=now
        ).usable
        is True
    )


@pytest.mark.django_db
def test_pause_suppresses_aging_only_supply_alerts_while_keeping_promo_panel_and_manual_refresh(
    owner_user: User, settings: Any
) -> None:
    """Paused watch suppresses aging-only supply alerts while keeping panel, promos, and manual refreshes."""
    settings.TELEGRAM_BOT_TOKEN = "123456:AAEtesttoken1234567890"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = -1001234567890
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)

    # Plan 1: fresh verified primary; watch stays paused and quote ages past 45m cutoff.
    plan_age = _make_plan(slug="pause-age-plan", cost_price=2_000_000, sale_price=3_800_000)
    sup_age, item_age = _make_supplier_and_item(
        key="sup_p5_age", product_id="op5_age", price="8.0000", usd_price="8.0000", fetched_at=now
    )
    lnk_age = supplier_watch.add_plan_link(plan_age.pk, item_age.pk)
    supplier_watch.verify_plan_link(lnk_age.pk, user=owner_user)

    # Plan 2: fresh verified primary with a scheduled promo crossing below cost while paused.
    plan_promo = _make_plan(
        slug="pause-promo-plan",
        cost_price=2_000_000,
        sale_price=3_800_000,
        promo_price=2_100_000,
        promo_starts_at=now + timedelta(minutes=10),
    )
    sup_promo, item_promo = _make_supplier_and_item(
        key="sup_p5_promo",
        product_id="op5_promo",
        price="8.0000",
        usd_price="8.0000",
        fetched_at=now + timedelta(minutes=45),
    )
    lnk_promo = supplier_watch.add_plan_link(plan_promo.pk, item_promo.pk)
    supplier_watch.verify_plan_link(lnk_promo.pk, user=owner_user)
    SupplierAlert.objects.all().delete()

    assert supplier_watch.get_watch_settings().watch_enabled is False

    # At +50m: plan_age is stale (age 50m > 45m), plan_promo is fresh (age 5m) and its promo is live!
    later = now + timedelta(minutes=50)
    created = supplier_watch.evaluate_periodic_watch_conditions(now=later)
    assert created == 1
    assert list(SupplierAlert.objects.values_list("kind", flat=True)) == [
        SupplierAlert.Kind.BELOW_COST
    ]
    assert (
        PlanWatchState.objects.get(plan=plan_age).supply_state
        == PlanWatchState.SupplyState.PRIMARY_USABLE
    )

    # Panel reading still honestly shows stale / unknown on plan_age while paused.
    lnk_age = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=lnk_age.pk)
    panel_supply = supplier_watch.evaluate_plan_supply(
        plan_age, [lnk_age], watch_interval_minutes=15, now=later
    )
    assert panel_supply.primary_eval is not None
    assert panel_supply.primary_eval.reading.freshness == "stale"
    assert (
        panel_supply.supply_state == PlanWatchState.SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP
    )

    # Manual refresh reporting confirmed OOS while paused STILL alerts immediately!
    item_promo.stock_status = "out_of_stock"
    item_promo.available = 0
    item_promo.save(update_fields=["stock_status", "available"])
    assert (
        supplier_watch.evaluate_supplier_after_refresh(
            sup_promo, catalog_succeeded=True, error_code="", refresh_job=None, finished=later
        )
        == 1
    )
    assert (
        SupplierAlert.objects.filter(
            kind=SupplierAlert.Kind.ALL_SUPPLY_OOS, plan=plan_promo
        ).count()
        == 1
    )

    # Once watch resumes, stale feed and stale-supply transition fire normally.
    supplier_watch.save_watch_settings(
        watch_enabled=True,
        watch_interval_minutes=15,
        hike_threshold_percent=3,
        drop_threshold_percent=5,
    )
    resumed_created = supplier_watch.evaluate_periodic_watch_conditions(now=later)
    assert resumed_created == 2
    assert (
        SupplierAlert.objects.filter(
            kind=SupplierAlert.Kind.SUPPLIER_STALE, supplier=sup_age
        ).count()
        == 1
    )
    assert (
        SupplierAlert.objects.filter(
            kind=SupplierAlert.Kind.NO_CONFIRMED_BACKUP, plan=plan_age
        ).count()
        == 1
    )


@pytest.mark.django_db
@pytest.mark.parametrize("event", ["rate_edit", "backup_refresh", "settings_save"])
def test_paused_watch_suppresses_aging_only_alerts_across_events(
    owner_user: User, monkeypatch: Any, event: str
) -> None:
    now = timezone.now()
    plan = _make_plan()
    _, primary = _make_supplier_and_item(key="sup_pause_primary", fetched_at=now)
    backup_supplier, backup = _make_supplier_and_item(key="sup_pause_backup", fetched_at=now)
    for item in (primary, backup):
        link = supplier_watch.add_plan_link(plan.pk, item.pk)
        supplier_watch.verify_plan_link(link.pk, user=owner_user)

    assert not supplier_watch.get_watch_settings().watch_enabled
    later = now + timedelta(minutes=46)
    assert supplier_watch.evaluate_periodic_watch_conditions(now=later) == 0
    monkeypatch.setattr(supplier_watch.timezone, "now", lambda: later)

    if event == "rate_edit":
        supplier_feed.save_shared_usdt_rate(290_000)
    elif event == "backup_refresh":
        backup_supplier.fetched_at = later
        backup_supplier.save(update_fields=["fetched_at"])
        supplier_watch.evaluate_supplier_after_refresh(
            backup_supplier, catalog_succeeded=True, error_code="", refresh_job=None, finished=later
        )
    else:
        supplier_watch.save_watch_settings(
            watch_enabled=False,
            watch_interval_minutes=15,
            hike_threshold_percent=3,
            drop_threshold_percent=5,
        )

    assert not SupplierAlert.objects.filter(
        plan=plan,
        kind__in=[
            SupplierAlert.Kind.NO_CONFIRMED_BACKUP,
            SupplierAlert.Kind.PRIMARY_UNUSABLE_BACKUP_READY,
        ],
    ).exists()
    assert (
        PlanWatchState.objects.get(plan=plan).supply_state
        == PlanWatchState.SupplyState.PRIMARY_USABLE
    )


@pytest.mark.django_db
def test_relinking_after_removing_last_link_preserves_monotonic_episode_sequence(
    owner_user: User, settings: Any
) -> None:
    """Removing the final link preserves PlanWatchState sequence so relinking never swallows future alerts."""
    settings.TELEGRAM_BOT_TOKEN = "123456:AAEtesttoken1234567890"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = -1001234567890
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)

    plan = _make_plan(slug="relink-seq-plan", cost_price=2_000_000, sale_price=3_800_000)
    sup, item = _make_supplier_and_item(
        key="sup_rl6", product_id="orl6", price="8.0000", usd_price="8.0000", fetched_at=now
    )
    lnk1 = supplier_watch.add_plan_link(plan.pk, item.pk)
    supplier_watch.verify_plan_link(lnk1.pk, user=owner_user)
    SupplierAlert.objects.all().delete()

    # Outage #1
    item.stock_status = "out_of_stock"
    item.available = 0
    item.save(update_fields=["stock_status", "available"])
    assert (
        supplier_watch.evaluate_supplier_after_refresh(
            sup, catalog_succeeded=True, error_code="", refresh_job=None, finished=now
        )
        == 1
    )
    assert SupplierAlert.objects.filter(kind=SupplierAlert.Kind.ALL_SUPPLY_OOS).count() == 1
    seq_after_first = PlanWatchState.objects.get(plan=plan).supply_episode_seq

    # Remove final link -> PlanWatchState stays with monotonic sequence; relinking emits no immediate alert.
    supplier_watch.remove_plan_link(lnk1.pk)
    ws_unlinked = PlanWatchState.objects.get(plan=plan)
    assert ws_unlinked.supply_episode_seq == seq_after_first
    assert (
        ws_unlinked.supply_state == PlanWatchState.SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP
    )

    item.stock_status = "in_stock"
    item.available = 5
    item.save(update_fields=["stock_status", "available"])
    lnk2 = supplier_watch.add_plan_link(plan.pk, item.pk)
    assert SupplierAlert.objects.filter(kind=SupplierAlert.Kind.ALL_SUPPLY_OOS).count() == 1
    supplier_watch.verify_plan_link(lnk2.pk, user=owner_user)

    # Outage #2 emits a second distinct ALL_SUPPLY_OOS alert with a strictly higher episode sequence!
    item.stock_status = "out_of_stock"
    item.available = 0
    item.save(update_fields=["stock_status", "available"])
    assert (
        supplier_watch.evaluate_supplier_after_refresh(
            sup,
            catalog_succeeded=True,
            error_code="",
            refresh_job=None,
            finished=now + timedelta(minutes=5),
        )
        == 1
    )
    alerts = list(
        SupplierAlert.objects.filter(kind=SupplierAlert.Kind.ALL_SUPPLY_OOS).order_by("pk")
    )
    assert len(alerts) == 2
    assert alerts[0].dedupe_key != alerts[1].dedupe_key
    assert PlanWatchState.objects.get(plan=plan).supply_episode_seq > seq_after_first


@pytest.mark.django_db
def test_zero_total_code_warns_of_mixed_cart_loss_and_panel_notes_eligibility(
    client: Any, owner_user: User
) -> None:
    """A 100% scoped code zeroing a 1-unit cart warns about positive mixed-cart loss."""
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    plan_a = _make_plan(slug="free100-a", cost_price=700_000, sale_price=1_000_000)
    plan_b = _make_plan(slug="free100-b", cost_price=700_000, sale_price=1_000_000)
    _, item = _make_supplier_and_item(
        key="sup_f7", product_id="of7", price="2.5000", usd_price="2.5000", fetched_at=now
    )
    lnk = supplier_watch.add_plan_link(plan_a.pk, item.pk)
    supplier_watch.verify_plan_link(lnk.pk, user=owner_user)

    code_free = DiscountCode.objects.create(
        code="FREE100",
        kind=DiscountCode.Kind.PERCENT,
        value=Decimal(100),
        scope=DiscountCode.Scope.SELECTED,
        is_active=True,
    )
    code_free.products.add(plan_a.product)
    # Nearby valid case: a 10% code still covers cost (900,000 >= 725,000) and adds no mixed-cart warning.
    DiscountCode.objects.create(
        code="SAFE10",
        kind=DiscountCode.Kind.PERCENT,
        value=Decimal(10),
        scope=DiscountCode.Scope.ALL,
        is_active=True,
    )

    # Confirm checkout accepts the mixed cart with total 1,000,000 and 0 revenue on plan_a.
    buyer = User.objects.create_user(phone="+989120000177")
    quote = order_services.quote_order(
        user=buyer,
        lines=[OrderLine(plan=plan_a, quantity=1), OrderLine(plan=plan_b, quantity=1)],
        discount_code="FREE100",
    )
    assert quote.subtotal == Decimal(2_000_000)
    assert quote.discount == Decimal(1_000_000)
    assert quote.total == Decimal(1_000_000)

    links = [PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=lnk.pk)]
    supply = supplier_watch.evaluate_plan_supply(plan_a, links, watch_interval_minutes=15, now=now)
    margin = supplier_watch.evaluate_plan_margin(
        plan_a, supply.margin_driving_eval, usdt_rate_toman=290_000, at=now
    )
    by_code = {c.code: c for c in margin.single_unit_codes}
    assert by_code["FREE100"].zero_total_refused is True
    assert by_code["SAFE10"].below_cost is False
    assert [(w.code, w.reason) for w in margin.cart_dependent_warnings] == [
        ("FREE100", "zero_line_in_mixed_cart")
    ]

    # Plan Review renders both the mixed-cart zero-line warning and the buyer-eligibility caption.
    client.force_login(owner_user)
    resp = client.get(
        reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan_a.pk})
    )
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "کمتر از قیمت تأمین یا حتی با ۰ تومان فروخته شود" in body
    assert "اگر کد هنوز ظرفیت داشته باشد" in body


@pytest.mark.django_db
def test_offer_rows_expose_owner_only_link_to_plan_shortcut(
    client: Any, owner_user: User, staff_user: User
) -> None:
    """Both offer lists lead to the offer's own page, where the owner alone links it."""
    plan = _make_plan(slug="shortcut-plan")
    sup, item = _make_supplier_and_item(key="sup_sc8", product_id="osc8")
    detail_url = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": sup.key})
    offers_url = reverse("admin:catalog_product_supplier_offers")
    offer_url = reverse("admin:catalog_product_supplier_offer", kwargs={"item_id": item.pk})
    link_url = reverse("admin:catalog_product_supplier_watch_link_create")
    plan_watch_url = reverse(
        "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
    )

    # Non-superuser staff remains refused on all three pages and the link endpoint.
    client.force_login(staff_user)
    assert client.get(detail_url).status_code == 403
    assert client.get(offers_url).status_code == 403
    assert client.get(offer_url).status_code == 403
    assert (
        client.post(link_url, {"plan_id": plan.pk, "supplier_item_id": item.pk}).status_code == 403
    )

    # Owner reaches the offer from both lists, and its page suggests the plan of that name.
    client.force_login(owner_user)
    for url in (detail_url, offers_url):
        resp = client.get(url)
        assert resp.status_code == 200
        assert f'href="{offer_url}?' in resp.content.decode()
    offer_body = client.get(offer_url).content.decode()
    assert link_url in offer_body
    assert f'name="supplier_item_id" value="{item.pk}"' in offer_body
    assert f'name="plan_id" value="{plan.pk}"' in offer_body

    post_resp = client.post(link_url, {"plan_id": plan.pk, "supplier_item_id": item.pk})
    assert post_resp.status_code == 302
    lnk = PlanSupplierLink.objects.get(plan=plan, supplier_item=item)
    assert post_resp["Location"] == f"{plan_watch_url}?linked={lnk.pk}#link-{lnk.pk}"

    # Redirected Plan Review highlights the just-linked card and renders suppliers before pricing.
    review_resp = client.get(post_resp["Location"])
    assert review_resp.status_code == 200
    review_body = review_resp.content.decode()
    assert f'id="link-{lnk.pk}"' in review_body
    assert "watch-link-card--just-linked" in review_body
    assert review_body.index("watch-chain-heading") < review_body.index("watch-approval-heading")
    assert "به‌تازگی اضافه شد" in review_body

    # Once linked, every view names the plan and its state, and the plan is not offered again.
    for url in (detail_url, offers_url, offer_url):
        body = client.get(url).content.decode()
        assert plan.title in body
        assert "در انتظار تأیید" in body
    adding = client.get(offer_url, {"add": "1", "plan_q": plan.product.name}).content.decode()
    assert plan.product.name in adding
    assert f'name="plan_id" value="{plan.pk}"' not in adding

    supplier_watch.verify_plan_link(lnk.pk, user=owner_user)
    for url in (detail_url, offers_url, offer_url):
        body = client.get(url).content.decode()
        assert re.search(r">\s*آماده\s*<", body)
        assert "نیاز به تأیید دوباره" not in body
    plan.duration_days = 60
    plan.save(update_fields=["duration_days"])
    for url in (detail_url, offers_url, offer_url):
        assert "نیاز به تأیید دوباره" in client.get(url).content.decode()


@pytest.mark.django_db
def test_product_and_plan_admin_show_owner_only_sourcing_summary(
    client: Any, owner_user: User, staff_user: User
) -> None:
    """Product and Plan admin lists and forms expose linked suppliers only to the owner."""
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(
        slug="chatgpt-sourcing", cost_price=1_000_000, sale_price=2_000_000, max_quantity=2
    )
    sup, item = _make_supplier_and_item(
        key="rainy_test",
        product_id="rainy-1",
        name="ChatGPT Plus 1 month full warranty",
        price="12.0000",
        usd_price="12.0000",
        available=5,
    )
    sup.display_name = "Rainystore"
    sup.save(update_fields=["display_name"])
    lnk = supplier_watch.add_plan_link(plan.pk, item.pk)
    plan_watch_url = reverse(
        "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
    )

    product_list_url = reverse("admin:catalog_product_changelist")
    product_change_url = reverse("admin:catalog_product_change", args=[plan.product_id])
    plan_list_url = reverse("admin:catalog_plan_changelist")
    plan_change_url = reverse("admin:catalog_plan_change", args=[plan.pk])

    # Owner sees the linked supplier and direct management link across all four pages.
    client.force_login(owner_user)
    for url in (product_list_url, product_change_url, plan_list_url, plan_change_url):
        resp = client.get(url)
        assert resp.status_code == 200
        body = resp.content.decode()
        assert "Rainystore" in body
        assert plan_watch_url in body
    change_body = client.get(product_change_url).content.decode()
    # The plan's own row names its suppliers, and the form's guide says how each plan stands.
    assert "plan-supply__links" in change_body
    assert "form-guide__plan" in change_body
    assert "ChatGPT Plus 1 month full warranty" in change_body
    # The address back to the form may stand before the link's own place on that page.
    assert re.search(rf'{re.escape(plan_watch_url)}(\?[^"#]*)?#link-{lnk.pk}"', change_body)

    # A ready link can stop covering the plan while its verification timestamp remains set.
    supplier_watch.verify_plan_link(lnk.pk, user=owner_user)
    for url in (product_list_url, plan_list_url):
        assert 'data-tone="done">آماده</span>' in client.get(url).content.decode()
    item.available = 1
    item.save(update_fields=["available"])
    for url in (product_list_url, plan_list_url):
        assert 'data-tone="done">آماده</span>' not in client.get(url).content.decode()
    item.available = 5
    item.save(update_fields=["available"])
    for url in (product_list_url, plan_list_url):
        assert 'data-tone="done">آماده</span>' in client.get(url).content.decode()
    plan.duration_days = 60
    plan.save(update_fields=["duration_days"])
    for url in (product_list_url, plan_list_url):
        assert 'data-tone="done">آماده</span>' not in client.get(url).content.decode()

    # Non-superuser staff with catalog permissions never sees supplier sourcing details.
    from django.contrib.auth.models import Permission

    perms = Permission.objects.filter(
        content_type__app_label="catalog",
        codename__in=["view_product", "change_product", "view_plan", "change_plan"],
    )
    staff_user.user_permissions.add(*perms)
    client.force_login(staff_user)
    for url in (product_list_url, product_change_url, plan_list_url, plan_change_url):
        resp = client.get(url)
        assert resp.status_code == 200
        body = resp.content.decode()
        assert "Rainystore" not in body
        assert "plan-supply__" not in body
        assert "form-guide__plan" not in body
        assert plan_watch_url not in body


@pytest.mark.django_db
def test_dashboard_bounds_drafts_and_shows_owner_only_supply_watch_and_grouped_sidebar(
    client: Any, owner_user: User, staff_user: User
) -> None:
    """Home dashboard bounds long draft lists, surfaces owner-only supply watch, and groups sidebar."""
    from django.contrib.auth.models import Permission

    cat, _ = Category.objects.get_or_create(slug="panel2-dash", defaults={"name": "هوش مصنوعی"})
    for idx in range(12):
        Product.objects.create(
            category=cat,
            name=f"Draft Service {idx:02d}",
            slug=f"draft-service-{idx:02d}",
            status=Product.Status.DRAFT,
        )
    Product.objects.get(slug="draft-service-00").save()
    plan = _make_plan(slug="dash-watch-plan")
    _, item = _make_supplier_and_item(key="dash_sup", product_id="d1")
    supplier_watch.add_plan_link(plan.pk, item.pk)

    watch_url = reverse("admin:catalog_product_supplier_watch")
    client.force_login(owner_user)
    body = client.get(reverse("admin:index")).content.decode()

    # Sidebar groups all operator sections cleanly.
    for group_title in (
        "عملیات روزانه",
        "فروشگاه",
        "تأمین و قیمت",
        "ویترین و تنظیمات",
        "گزارش و پیام‌ها",
    ):
        assert group_title in body

    # The eight drafts touched last, newest first, and a link to all of them.
    drafts = re.findall(r"<bdi>Draft Service (\d\d)</bdi>", body)
    assert drafts == ["00", "11", "10", "09", "08", "07", "06", "05"]
    assert "مشاهده‌ی همه‌ی ۱۲ پیش‌نویس" in body

    # The owner's numbers of the linked plans, each leading to the plans it counts.
    assert f'href="{watch_url}?filter=all"' in body
    assert f'href="{watch_url}?filter=attention"' in body
    home_response = client.get(reverse("admin:index"))
    watch_response = client.get(watch_url)
    summary = home_response.context["supply_watch"]
    assert summary["linked"] == watch_response.context["total_linked_plans"] == 1
    assert summary["attention"] == watch_response.context["attention_count"] == 1
    assert summary["below_cost"] == watch_response.context["below_cost_count"]
    assert summary["unread_alerts"] == watch_response.context["unread_alerts"]

    # Staff who may open the catalogue still never see the owner's numbers.
    perms = Permission.objects.filter(
        content_type__app_label="catalog",
        codename__in=["view_product", "view_plan"],
    )
    staff_user.user_permissions.add(*perms)
    client.force_login(staff_user)
    staff_body = client.get(reverse("admin:index")).content.decode()
    assert "panel-catalog-title" in staff_body
    assert watch_url not in staff_body


def test_watch_links_to_unread_alerts_older_than_the_recent_page(client, owner_user, settings):
    supplier, _ = _make_supplier_and_item()
    now = timezone.now()
    SupplierAlert.objects.bulk_create(
        [
            SupplierAlert(
                supplier=supplier,
                dedupe_key=f"alert-page-{idx}",
                kind=SupplierAlert.Kind.PRICE_HIKE,
                title=f"Alert {idx}",
                status=SupplierAlert.Status.SENT,
                created_at=now - timedelta(minutes=idx),
                acknowledged_at=now if idx < 50 else None,
            )
            for idx in range(101)
        ]
    )
    client.force_login(owner_user)
    watch_url = reverse("admin:catalog_product_supplier_watch")
    home = client.get(reverse("admin:index"))
    assert home.context["supply_watch"]["unread_alerts"] == 51
    assert f"{watch_url}?alerts=unread#watch-alerts-heading" in home.content.decode()
    # The unread alerts come first even when newer ones have been read, all of them reachable.
    opened = client.get(watch_url)
    assert opened.context["unread_alerts"] == 51
    assert all(not entry["alert"].acknowledged_at for entry in opened.context["recent_alerts"])
    recent = client.get(watch_url, {"alerts": "all"})
    assert all(entry["alert"].acknowledged_at for entry in recent.context["recent_alerts"])
    unread = client.get(watch_url, {"alerts": "unread"})
    assert len(unread.context["recent_alerts"]) == 20
    assert all(not entry["alert"].acknowledged_at for entry in unread.context["recent_alerts"])
    assert unread.context["alerts_pager"]["next"]
    last_page = client.get(watch_url, {"alerts": "unread", "alerts_page": 3})
    assert [entry["alert"].title for entry in last_page.context["recent_alerts"]] == [
        f"Alert {idx}" for idx in range(90, 101)
    ]
    supplier_watch.save_watch_settings(
        watch_enabled=True,
        watch_interval_minutes=15,
        hike_threshold_percent=3,
        drop_threshold_percent=5,
    )
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    english = client.get(watch_url, {"alerts": "unread"})
    assert english.status_code == 200
    assert "Alert on a 3% rise or 5% drop" in english.content.decode()


def test_home_watch_and_plan_review_follow_live_supply_when_watch_is_paused(client, owner_user):
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan()
    supplier, primary = _make_supplier_and_item()
    link = supplier_watch.add_plan_link(plan.pk, primary.pk)
    supplier_watch.verify_plan_link(link.pk, user=owner_user)
    client.force_login(owner_user)
    home_url = reverse("admin:index")
    watch_url = reverse("admin:catalog_product_supplier_watch")
    assert client.get(watch_url).context["attention_count"] == 0
    assert client.get(home_url).context["supply_watch"]["attention"] == 0
    # Two hours old is still up to date on every page; the panel's one limit is six.
    supplier.fetched_at = timezone.now() - timedelta(hours=2)
    supplier.save(update_fields=["fetched_at"])
    assert client.get(watch_url).context["attention_count"] == 0
    supplier.fetched_at = timezone.now() - timedelta(hours=7)
    supplier.save(update_fields=["fetched_at"])
    assert client.get(watch_url).context["attention_count"] == 1
    assert client.get(home_url).context["supply_watch"]["attention"] == 1
    supplier.fetched_at = timezone.now()
    supplier.save(update_fields=["fetched_at"])
    _, backup = _make_supplier_and_item(key="backup", product_id="backup")
    supplier_watch.add_plan_link(plan.pk, backup.pk)
    plan_url = reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])
    # An unconfirmed backup is a question to settle; the plan itself can still be supplied.
    plan_review = client.get(plan_url)
    assert plan_review.context["supply_tone"] == "done"
    assert [step["tone"] for step in plan_review.context["decisions"]] == ["attention"]
    assert client.get(watch_url).context["attention_count"] == 1
    assert client.get(home_url).context["supply_watch"]["attention"] == 1
    supplier.fetched_at = timezone.now() - timedelta(hours=7)
    supplier.save(update_fields=["fetched_at"])
    assert client.get(watch_url).context["attention_count"] == 1
    assert client.get(home_url).context["supply_watch"]["attention"] == 1
    stale_review = client.get(plan_url)
    assert stale_review.context["supply_tone"] != "done"
    # An old list needs a refresh, not another supplier.
    assert {step["tone"] for step in stale_review.context["decisions"]} == {"attention"}


@pytest.mark.django_db(transaction=True)
def test_migration_0060_reversible_round_trip() -> None:
    executor = MigrationExecutor(connection)
    executor.migrate([("catalog", "0059_reclassify_supplier_sections")])
    executor = MigrationExecutor(connection)
    executor.migrate([("catalog", "0060_supplier_watch")])
    settings_row = supplier_watch.get_watch_settings()
    assert settings_row.watch_enabled is False
    assert settings_row.watch_interval_minutes == 15
