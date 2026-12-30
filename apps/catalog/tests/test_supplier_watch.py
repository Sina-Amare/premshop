"""Acceptance, concurrency, security, discount, and migration tests for supplier watch."""

from __future__ import annotations

import json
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


def _links(plan: Plan) -> list[PlanSupplierLink]:
    return list(supplier_watch.plan_links([plan.pk]))


def _supply(plan: Plan, **extra: Any) -> supplier_watch.PlanSupplySummary:
    return supplier_watch.evaluate_plan_supply(
        plan,
        _links(plan),
        usdt_rate_toman=supplier_feed.get_shared_usdt_rate(),
        state=PlanWatchState.objects.filter(plan=plan).first(),
        **extra,
    )


@pytest.mark.django_db
def test_an_offer_is_read_from_the_last_list_whatever_the_refresh_after_it_did() -> None:
    now = timezone.now()

    def read(**facts: Any) -> supplier_watch.OfferReading:
        _, item = _make_supplier_and_item(product_id=f"p-{facts['key']}", **facts)
        return supplier_watch.classify_offer_reading(item, item.supplier, now=now)

    assert read(key="has", available=87).state == "in_stock"
    # The balance could not be read; the list was.
    wallet = read(key="wallet", available=368, wallet_error_code="timeout")
    assert (wallet.state, wallet.has_wallet_warning) == ("in_stock", True)
    assert wallet.wallet_error_code == "timeout"
    assert read(key="by-hand", stock_status="manual", available=None).state == "manual"
    assert read(key="out", stock_status="out_of_stock", available=0).state == "confirmed_oos"
    missing = read(
        key="not-listed",
        catalog_mode=SupplierSnapshot.CatalogMode.IN_STOCK_ONLY,
        stock_status="out_of_stock",
        available=0,
        stock_inferred_oos=True,
    )
    assert missing.state == "inferred_oos"
    assert read(key="gone", is_active=False).state == "confirmed_oos"
    assert read(key="odd", stock_status="unknown", available=None).state == "unknown"
    never = read(key="never", fetched_at=None)
    assert (never.state, never.freshness, never.is_silent) == ("unknown", "never", False)

    # A list that could not be replaced still says what there was, and how sure that is.
    failed = read(key="failed", available=40, last_error_code="timeout")
    assert (failed.state, failed.freshness, failed.is_silent) == ("in_stock", "unverified", False)
    long_ago = now - timedelta(hours=7)
    silent = read(key="silent", available=40, last_error_code="timeout", fetched_at=long_ago)
    assert (silent.state, silent.is_silent) == ("in_stock", True)


@pytest.mark.django_db
def test_one_offer_is_judged_by_what_it_is_and_by_what_the_operator_said(owner_user: User) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(max_quantity=3, sale_price=3_800_000)
    _, item = _make_supplier_and_item(key="sup_p", product_id="o_p", available=5)
    link = supplier_watch.add_plan_link(plan.pk, item.pk, user=owner_user)

    # Choosing the offer is the confirmation of it.
    assert (link.verified_at is not None, link.verified_by) == (True, owner_user)
    supply = _supply(plan)
    assert supply.supply_state == supplier_watch.FROM_THE_FIRST
    assert (supply.cost, supply.stock) == (1_977_800, 5)

    # Fewer left than one customer may order: the cart takes what is left, nothing is stopped.
    SupplierItem.objects.filter(pk=item.pk).update(available=2)
    assert _supply(plan).supply_state == supplier_watch.FROM_THE_FIRST
    assert _supply(plan).stock == 2

    # What the plan can never be ordered from is linked and shown, and no word makes it usable.
    _, unfit = _make_supplier_and_item(key="twos", product_id="twos", available=20, min_quantity=2)
    refused = supplier_watch.add_plan_link(plan.pk, unfit.pk, user=owner_user)
    assert refused.verified_at is None
    with pytest.raises(supplier_watch.WatchServiceError) as caught:
        supplier_watch.verify_plan_link(refused.pk, user=owner_user)
    assert caught.value.code == "incompatible_min_quantity"
    ev = next(ev for ev in _supply(plan).link_evals if ev.link.pk == refused.pk)
    assert (ev.usable, supplier_watch.link_state(ev).key) == (False, "mismatch")
    supplier_watch.remove_plan_link(refused.pk)

    # The supplier rewrites its text, or the shop its promise: said on the page, sold as before.
    SupplierItem.objects.filter(pk=item.pk).update(description="Changed to a 24H warranty only")
    ev = _supply(plan).link_evals[0]
    assert (ev.verification_status, ev.usable) == ("offer_drifted", True)
    assert supplier_watch.link_state(ev).key == "drifted"
    supplier_watch.verify_plan_link(link.pk, user=owner_user)
    Product.objects.filter(pk=plan.product_id).update(warranty=Product.Warranty.FULL_PERIOD)
    plan = Plan.objects.select_related("product").get(pk=plan.pk)
    ev = _supply(plan).link_evals[0]
    assert (ev.verification_status, ev.usable) == ("promise_drifted", True)
    assert supplier_watch.link_state(ev).key == "ready"

    # A length that is another one waits for one word, and again once either side changes.
    Plan.objects.filter(pk=plan.pk).update(duration_days=90)
    SupplierItem.objects.filter(pk=item.pk).update(duration_days=30)
    plan = Plan.objects.select_related("product").get(pk=plan.pk)
    supply = _supply(plan)
    assert supplier_watch.link_state(supply.link_evals[0]).key == "unverified"
    assert supply.supply_state == supplier_watch.UNDECIDED
    supplier_watch.verify_plan_link(link.pk, user=owner_user, note="Three of them, one a month.")
    assert _supply(plan).supply_state == supplier_watch.FROM_THE_FIRST


@pytest.mark.django_db
def test_checkout_exact_discount_analysis_and_cart_dependent_warning(owner_user: User) -> None:
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    plan_a = _make_plan(slug="item-a", cost_price=800_000, sale_price=1_000_000)
    plan_b = _make_plan(slug="item-b", cost_price=500_000, sale_price=1_000_000)
    _, item_a = _make_supplier_and_item(
        key="sup_da", product_id="oa", price="3.0000", usd_price="3.0000"
    )
    supplier_watch.add_plan_link(plan_a.pk, item_a.pk)
    plan_a.refresh_from_db()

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
    margin = supplier_watch.evaluate_plan_margin(plan_a, cost=_supply(plan_a).cost, at=now)
    assert margin.estimated_cost == plan_a.cost_price == 870_000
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
    """Prices approved from a supplier's quote, as the panel did until ADR-0035, wrote the
    supplier, its quote and the rate into the histories of the plan and the product, which
    anybody with a catalogue permission may open. Those entries stay in the database."""
    plan = _make_plan(slug="history-plan", cost_price=2_610_000, sale_price=3_800_000)
    written = [
        "پیشنهاد مرجع: sup_hist · o_hist",
        "نقل‌قول تأمین‌کننده: $9.00 با نرخ تتر ۲۹۰,۰۰۰ تومان",
        "قیمت تأمین از ۲,۰۰۰,۰۰۰ تومان به ۲,۶۱۰,۰۰۰ تومان",
        "قیمت فروش از ۳,۷۰۰,۰۰۰ تومان به ۳,۸۰۰,۰۰۰ تومان",
    ]
    for row in (plan, plan.product):
        LogEntry.objects.create(
            user=owner_user,
            content_type=ContentType.objects.get_for_model(row),
            object_id=str(row.pk),
            object_repr=str(row),
            action_flag=2,
            change_message=json.dumps([{"changed": {"fields": written}}], ensure_ascii=False),
        )
    # What a price set today adds names no supplier in the first place.
    supplier_watch.save_sale_price(
        plan_id=plan.pk,
        token=supplier_watch.build_price_token(plan),
        user=owner_user,
        new_sale_price=Decimal(3_900_000),
        min_profit=None,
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
        assert "قیمت تأمین از" in body and "قیمت تأمین در همان لحظه" in body
    viewer.user_permissions.set(looks)
    for body in read(viewer):
        assert not [word for word in private if word in body]
        assert "قیمت تأمین" not in body
        assert body.count("قیمت فروش از") == 2, "the rest of both entries is still there"
    # Whoever may change a plan has its cost on the form, and in its history too.
    viewer.user_permissions.add(Permission.objects.get(codename="change_plan"))
    for body in read(User.objects.get(pk=viewer.pk)):
        assert not [word for word in private if word in body]
        assert "قیمت تأمین از" in body and "قیمت تأمین در همان لحظه" in body
    # Only the page leaves them out.
    assert "sup_hist" in LogEntry.objects.filter(object_id=str(plan.pk)).last().change_message


@pytest.mark.django_db
def test_the_price_form_sets_the_sale_price_and_leaves_the_cost_to_the_supplier(
    owner_user: User,
) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(
        slug="approve-plan", cost_price=2_000_000, sale_price=3_800_000, promo_price=2_700_000
    )
    _, item = _make_supplier_and_item(
        key="sup_ap", product_id="o_ap", price="9.0000", usd_price="9.0000"
    )
    supplier_watch.add_plan_link(plan.pk, item.pk)
    plan.refresh_from_db()
    assert plan.cost_price == Decimal(2_610_000)
    token = supplier_watch.build_price_token(plan)

    def save(**asked: Any) -> Plan:
        given = {"token": token, "new_sale_price": Decimal(3_900_000), "min_profit": None, **asked}
        return supplier_watch.save_sale_price(plan_id=plan.pk, user=owner_user, **given)

    def refused(**asked: Any) -> str:
        with pytest.raises(supplier_watch.WatchServiceError) as caught:
            save(**asked)
        plan.refresh_from_db()
        assert (plan.sale_price, plan.promo_price) == (3_800_000, 2_700_000)
        return caught.value.code

    # Each refusal leaves the plan as it was.
    assert refused(token="nonsense") == "invalid_token"  # noqa: S106
    assert refused(token=supplier_watch.build_price_token(_make_plan(slug="another"))) == (
        "invalid_token"
    )
    assert refused(new_sale_price=Decimal(0)) == "invalid_sale"
    assert refused(promo_action="update") == "invalid_promo"
    assert refused(promo_action="update", new_promo_price=Decimal(3_900_000)) == "promo_above_sale"
    assert refused(new_sale_price=Decimal(2_650_000)) == "promo_above_sale"
    assert refused(new_sale_price=Decimal(2_600_000), promo_action="clear") == (
        "loss_confirmation_required"
    )
    assert refused(promo_action="update", new_promo_price=Decimal(2_600_000)) == (
        "loss_confirmation_required"
    )

    # The supplier has moved its price while the form was open: the profit on it is another one.
    SupplierItem.objects.filter(pk=item.pk).update(
        price_amount=Decimal("9.2"), usd_equivalent_price=Decimal("9.2")
    )
    supplier_watch.evaluate_periodic_watch_conditions()
    plan.refresh_from_db()
    assert plan.cost_price == Decimal(2_668_000)
    assert refused() == "plan_changed"

    token = supplier_watch.build_price_token(plan)
    saved = save(new_sale_price=Decimal(3_950_000), promo_action="clear")
    plan.refresh_from_db()
    assert (plan.sale_price, plan.promo_price) == (3_950_000, None)
    assert (plan.cost_price, plan.supplier_stock) == (2_668_000, 10)
    assert plan.price_confirmed_at == saved.price_confirmed_at is not None

    logs = [
        LogEntry.objects.filter(
            content_type=ContentType.objects.get_for_model(row), object_id=str(row.pk)
        )
        for row in (plan, plan.product)
    ]
    assert [entries.count() for entries in logs] == [1, 1]
    message = logs[0].get().change_message
    assert "قیمت فروش از ۳,۸۰۰,۰۰۰ تومان به ۳,۹۵۰,۰۰۰ تومان" in message
    assert "قیمت تأمین در همان لحظه: ۲,۶۶۸,۰۰۰ تومان" in message
    assert "قیمت تخفیفی از ۲,۷۰۰,۰۰۰ تومان به خالی" in message
    assert "sup_ap" not in message


@pytest.mark.django_db
def test_a_loss_that_was_agreed_to_holds_until_the_cost_or_the_price_moves_on(
    owner_user: User,
) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(slug="loss-plan", sale_price=3_000_000)
    _, item = _make_supplier_and_item(price="11.0000", usd_price="11.0000")
    supplier_watch.add_plan_link(plan.pk, item.pk)
    plan.refresh_from_db()
    assert (plan.cost_price, plan.stock_left) == (3_190_000, 0)

    def sells(usd: str) -> bool:
        SupplierItem.objects.filter(pk=item.pk).update(usd_equivalent_price=Decimal(usd))
        supplier_watch.evaluate_periodic_watch_conditions()
        plan.refresh_from_db()
        return plan.is_in_stock

    supplier_watch.save_sale_price(
        plan_id=plan.pk,
        token=supplier_watch.build_price_token(plan),
        user=owner_user,
        new_sale_price=Decimal(3_000_000),
        min_profit=None,
        confirm_loss=Decimal(3_000_000),
    )
    assert "تأیید فروش با ضرر" in LogEntry.objects.latest("pk").change_message
    assert sells("11.0")
    assert not sells("11.1"), "a bigger loss than the one agreed to"
    assert sells("10.9")
    # A price that covers the cost leaves nothing to agree to, and the next loss asks again.
    plan.refresh_from_db()
    supplier_watch.save_sale_price(
        plan_id=plan.pk,
        token=supplier_watch.build_price_token(plan),
        user=owner_user,
        new_sale_price=Decimal(3_170_000),
        min_profit=None,
    )
    assert PlanWatchState.objects.get(plan=plan).accepted_cost is None
    assert not sells("11.0")


@pytest.mark.django_db(transaction=True)
def test_a_new_rate_waits_for_a_price_that_is_being_saved(
    owner_user: User, monkeypatch: Any
) -> None:
    """Both end in the cost and the stock of the same plan, so the second reads what the first
    one wrote."""
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(slug="race-plan", cost_price=2_000_000, sale_price=3_800_000)
    _, item = _make_supplier_and_item(
        key="sup_race", product_id="o_race", price="8.0000", usd_price="8.0000"
    )
    supplier_watch.add_plan_link(plan.pk, item.pk)
    plan.refresh_from_db()
    token = supplier_watch.build_price_token(plan)

    price_holds_the_plan, rate_is_saved = threading.Event(), threading.Event()
    log_price_change = supplier_watch.log_price_change
    waited: list[bool] = []

    def hold(**kwargs: Any) -> None:
        # The last step before the price is committed.
        price_holds_the_plan.set()
        waited.append(not rate_is_saved.wait(timeout=0.4))
        log_price_change(**kwargs)

    def save_rate() -> None:
        close_old_connections()
        try:
            assert price_holds_the_plan.wait(timeout=5)
            supplier_feed.save_shared_usdt_rate(500_000)
            rate_is_saved.set()
        finally:
            connections.close_all()

    monkeypatch.setattr(supplier_watch, "log_price_change", hold)
    writer = threading.Thread(target=save_rate)
    writer.start()
    supplier_watch.save_sale_price(
        plan_id=plan.pk,
        token=token,
        user=owner_user,
        new_sale_price=Decimal(3_900_000),
        min_profit=None,
    )
    writer.join(timeout=5)

    assert waited == [True] and rate_is_saved.is_set()
    plan.refresh_from_db()
    # 8 dollars at the new rate, more than the new price: whichever came first, this holds.
    assert (plan.cost_price, plan.sale_price, plan.supplier_stock) == (4_000_000, 3_900_000, 0)


@pytest.mark.django_db
def test_an_alert_is_sent_once_for_what_happened_and_none_for_the_operators_own_step(
    owner_user: User, settings: Any
) -> None:
    settings.TELEGRAM_BOT_TOKEN = "123456:AAEtesttoken1234567890"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = -1001234567890
    settings.PANEL_URL = "https://panel.example.test"
    Kind = SupplierAlert.Kind
    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    supplier_watch.save_watch_settings(
        watch_interval_minutes=15, hike_threshold_percent=3, drop_threshold_percent=5
    )
    plan = _make_plan(slug="alert-plan", cost_price=2_000_000, sale_price=3_500_000)
    sup_a, item_a = _make_supplier_and_item(
        key="sup_al_a", product_id="oa1", price="10.0000", usd_price="10.0000"
    )
    sup_b, item_b = _make_supplier_and_item(
        key="sup_al_b", product_id="ob1", price="10.5000", usd_price="10.5000"
    )

    def told(supplier: SupplierSnapshot, *, minutes: int, error: str = "", **facts: Any) -> list:
        """What one refresh of a supplier makes the panel say."""
        if facts:
            supplier.catalog_items.update(**facts)
        known = set(SupplierAlert.objects.values_list("pk", flat=True))
        supplier.last_error_code = error
        supplier.save(update_fields=["last_error_code"])
        made = supplier_watch.evaluate_supplier_after_refresh(
            supplier,
            catalog_succeeded=not error,
            error_code=error,
            refresh_job=None,
            finished=now + timedelta(minutes=minutes),
        )
        new = list(SupplierAlert.objects.exclude(pk__in=known).order_by("pk"))
        assert made == len(new)
        return new

    def price(usd: str) -> dict[str, Decimal]:
        return {"price_amount": Decimal(usd), "usd_equivalent_price": Decimal(usd)}

    # Linking, a rate and a price are the operator's own steps: the page says what came of them.
    supplier_watch.add_plan_link(plan.pk, item_a.pk)
    link_b = supplier_watch.add_plan_link(plan.pk, item_b.pk)
    supplier_feed.save_shared_usdt_rate(400_000)
    assert PlanWatchState.objects.get(plan=plan).supply_state == supplier_watch.STOPPED_FOR_LOSS
    supplier_feed.save_shared_usdt_rate(290_000)
    supplier_watch.set_primary_link(link_b.pk)
    supplier_watch.move_plan_link(link_b.pk, "down")
    assert not SupplierAlert.objects.exists()

    # Two moves of two percent: the second passes the limit, and is counted from the start.
    assert told(sup_a, minutes=1, **price("10.2")) == []
    (hike,) = told(sup_a, minutes=2, **price("10.4"))
    assert (hike.kind, hike.silent, hike.severity) == (Kind.PRICE_HIKE, False, "urgent")
    assert "۳,۰۱۶,۰۰۰" in hike.body_html
    review = reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])
    assert f'href="https://panel.example.test{review}"' in hike.body_html
    assert told(sup_a, minutes=3) == []

    # It runs out and the next one takes over. Both lists come in, and it is said once.
    (moved,) = told(sup_a, minutes=4, stock_status="out_of_stock", available=0)
    assert (moved.kind, moved.silent) == (Kind.PRIMARY_UNUSABLE_BACKUP_READY, True)
    assert "sup_al_b" in moved.body_html and "sup_al_a" in moved.body_html
    assert told(sup_b, minutes=5) == [] and told(sup_a, minutes=6) == []

    # Nobody has it: the sale has stopped and that rings.
    (stopped,) = told(sup_b, minutes=7, stock_status="out_of_stock", available=0)
    assert (stopped.kind, stopped.silent, stopped.severity) == (
        Kind.ALL_SUPPLY_OOS,
        False,
        "urgent",
    )
    moved.refresh_from_db()
    assert moved.acknowledged_at is not None, "answered by what has happened since"
    assert told(sup_a, minutes=8) == []

    # The first one returns, and the plan is on sale again: said, and nothing to do.
    (back,) = told(sup_a, minutes=9, stock_status="in_stock", available=4)
    assert (back.kind, back.silent) == (Kind.PRIMARY_RECOVERED, True)
    assert back.title.startswith("فروش دوباره شروع شد") and back.acknowledged_at is not None

    # Past the customer's price with no other supplier: stopped, with the loss that would be made.
    (loss,) = told(sup_a, minutes=10, **price("12.5"))
    assert (loss.kind, loss.silent) == (Kind.BELOW_COST, False)
    assert "۱۲۵,۰۰۰" in loss.body_html

    # A discount that begins by itself stops a sale between two lists.
    told(sup_a, minutes=11, **price("10.4"))
    Plan.objects.filter(pk=plan.pk).update(
        promo_price=2_950_000, promo_starts_at=now + timedelta(minutes=20)
    )
    known = SupplierAlert.objects.count()
    assert supplier_watch.evaluate_periodic_watch_conditions(now=now + timedelta(minutes=19)) == 0
    assert supplier_watch.evaluate_periodic_watch_conditions(now=now + timedelta(minutes=21)) == 1
    assert SupplierAlert.objects.latest("pk").kind == Kind.BELOW_COST
    assert supplier_watch.evaluate_periodic_watch_conditions(now=now + timedelta(minutes=22)) == 0
    assert SupplierAlert.objects.count() == known + 1

    # A supplier that cannot be read is told at the second failure, and its return once.
    Plan.objects.filter(pk=plan.pk).update(promo_price=None, promo_starts_at=None)
    supplier_watch.evaluate_periodic_watch_conditions(now=now + timedelta(minutes=23))
    assert told(sup_a, minutes=30, error="timeout") == []
    (failing,) = told(sup_a, minutes=45, error="timeout")
    assert (failing.kind, failing.silent) == (Kind.SUPPLIER_UNVERIFIED, False)
    assert told(sup_a, minutes=60, error="timeout") == []
    (answers,) = told(sup_a, minutes=75)
    assert (answers.kind, answers.silent) == (Kind.SUPPLIER_RECOVERED, True)
    failing.refresh_from_db()
    assert None not in (failing.acknowledged_at, answers.acknowledged_at), "nothing left to do"


@pytest.mark.django_db
@pytest.mark.parametrize("spares", [(False,), (True,), (True, False)])
def test_a_failing_list_promises_another_supplier_only_where_there_is_one(
    spares: tuple[bool, ...],
) -> None:
    now = timezone.now()
    failing, offer = _make_supplier_and_item(key="failing")
    _, spare = _make_supplier_and_item(key="spare", product_id="offer-2")
    for n, has_spare in enumerate(spares):
        plan = _make_plan(slug=f"plan-{n}")
        supplier_watch.add_plan_link(plan.pk, offer.pk)
        if has_spare:
            supplier_watch.add_plan_link(plan.pk, spare.pk)
    for minutes in (0, 15):
        supplier_watch.evaluate_supplier_after_refresh(
            failing,
            catalog_succeeded=False,
            error_code="timeout",
            refresh_job=None,
            finished=now + timedelta(minutes=minutes),
        )
    told = SupplierAlert.objects.get(kind=SupplierAlert.Kind.SUPPLIER_UNVERIFIED).body_html
    assert ("به تأمین‌کننده‌ی جایگزینش می‌رود" in told) == any(spares)
    assert ("بعد از شش ساعت هم با همین قیمت و موجودی فروخته می‌شود" in told) == (not all(spares))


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
def test_alerts_that_wait_are_sent_while_nothing_else_is_going_on(
    monkeypatch: Any, settings: Any
) -> None:
    settings.TELEGRAM_BOT_TOKEN = "123456:AAEtesttoken1234567890"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = -100999888777
    supplier, _ = _make_supplier_and_item()
    waiting = SupplierAlert.objects.create(
        dedupe_key="waiting",
        kind=SupplierAlert.Kind.ALL_SUPPLY_OOS,
        severity=SupplierAlert.Severity.URGENT,
        silent=False,
        supplier=supplier,
        title="فروش متوقف شد",
        body_html="<b>هشدار قبلی</b>",
        status=SupplierAlert.Status.PENDING,
        next_attempt_at=timezone.now(),
    )
    monkeypatch.setattr(telegram, "send_message", lambda *_a, **_k: {"message_id": 404})
    assert supplier_watch.deliver_due_supplier_alerts() == 1
    waiting.refresh_from_db()
    assert waiting.status == SupplierAlert.Status.SENT


@pytest.mark.django_db
def test_a_number_of_thousands_of_digits_is_refused_and_breaks_nothing(
    client: Any, owner_user: User
) -> None:
    # Python raises on such a number, which used to reach the operator as a broken page.
    endless = "9" * 5000
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(slug="endless")
    _, item = _make_supplier_and_item()
    supplier_watch.add_plan_link(plan.pk, item.pk)
    client.force_login(owner_user)
    plan_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk})
    assert client.get(plan_url, {"linked": endless}).status_code == 200
    page = client.get(plan_url)
    form = {
        "price_token": page.context["price_token"],
        "new_sale_price": "3850000",
        "promo_action": "keep",
    }
    approve = page.context["approve_url"]
    refused = client.post(approve, {**form, "new_sale_price": endless})
    assert refused.status_code == 400
    assert refused.context["approval_error"] == "مبلغ را به تومان و بدون اعشار وارد کنید."
    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (1_977_800, 3_800_000)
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
def test_prices_rates_refreshes_and_orders_at_once_never_deadlock(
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
    supplier_watch.add_plan_link(plan.pk, item.pk)

    errors: list[BaseException] = []
    err_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def record_exc(exc: BaseException) -> None:
        if isinstance(exc, supplier_watch.WatchServiceError):
            return
        with err_lock:
            errors.append(exc)

    def worker_price() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            for step in range(4):
                seen = Plan.objects.select_related("product").get(pk=plan.pk)
                try:
                    supplier_watch.save_sale_price(
                        plan_id=plan.pk,
                        token=supplier_watch.build_price_token(seen),
                        user=owner_user,
                        new_sale_price=Decimal(4_200_000 + step * 10_000),
                        min_profit=None,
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
        threading.Thread(target=worker_price),
        threading.Thread(target=worker_fx),
        threading.Thread(target=worker_refresh_eval),
        threading.Thread(target=worker_checkout),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert errors == []
    # Whoever came last wrote from what all the others had left behind: the last rate, and the
    # supplier's ten less the four that were ordered.
    plan.refresh_from_db()
    assert (plan.cost_price, plan.supplier_stock) == (2_030_000, 6)
    assert supplier_watch.evaluate_periodic_watch_conditions() == 0
    plan.refresh_from_db()
    assert (plan.cost_price, plan.supplier_stock) == (2_030_000, 6)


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
def test_a_price_form_is_judged_by_the_clock_after_it_has_its_turn(
    owner_user: User, monkeypatch: Any
) -> None:
    """A discount can start while a price waits for the locks: the operator has not seen it."""
    t0 = timezone.now()
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan(
        slug="clk-promo",
        sale_price=3_800_000,
        promo_price=2_500_000,
        promo_starts_at=t0 + timedelta(minutes=1),
    )
    token = supplier_watch.build_price_token(plan, at=t0)
    clock = [t0]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    lock_plan = supplier_watch._lock_plan

    def after(delta: timedelta) -> None:
        def waited(*args: int) -> Any:
            found = lock_plan(*args)
            clock[0] = t0 + delta
            return found

        monkeypatch.setattr(supplier_watch, "_lock_plan", waited)

    after(timedelta(minutes=2))
    asked: dict[str, Any] = {
        "plan_id": plan.pk,
        "token": token,
        "user": owner_user,
        "new_sale_price": Decimal(3_900_000),
        "min_profit": None,
    }
    with pytest.raises(supplier_watch.StaleApprovalError) as caught:
        supplier_watch.save_sale_price(**asked)
    assert caught.value.code == "plan_changed"
    plan.refresh_from_db()
    assert plan.sale_price == Decimal(3_800_000)

    after(timedelta(seconds=30))
    saved = supplier_watch.save_sale_price(**asked)
    assert saved.sale_price == Decimal(3_900_000)
    assert saved.price_confirmed_at == t0 + timedelta(seconds=30)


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
    # Another length than the plan's: the one kind of offer that waits for a word.
    SupplierItem.objects.filter(pk=item.pk).update(name="ChatGPT Plus 3M")
    lnk = supplier_watch.add_plan_link(plan.pk, item.pk)
    assert lnk.verified_at is None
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
    SupplierItem.objects.filter(pk=item.pk).update(
        description="28-day warranty only for account death; Codex excluded."
    )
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
    Plan.objects.filter(pk=plan.pk).update(duration_days=60)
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
    plan.refresh_from_db()
    assert plan.cost_price == Decimal(1_977_800), "the word puts the plan on this supplier"


@pytest.mark.django_db
def test_an_offer_of_another_kind_waits_for_one_word_and_the_right_kind_does_not(
    owner_user: User,
) -> None:
    """Most suppliers call every product an account, so only one that says outright it is a ready
    account is held back from a plan activated on the customer's own, and the other way round."""

    def linked(plan: Plan, key: str, **facts: Any) -> supplier_watch.LinkUsability:
        access = facts.pop("access_type", "")
        _, item = _make_supplier_and_item(key=key, product_id=key, **facts)
        SupplierItem.objects.filter(pk=item.pk).update(access_type=access)
        link = supplier_watch.add_plan_link(plan.pk, item.pk, user=owner_user)
        return next(ev for ev in _supply(plan).link_evals if ev.link.pk == link.pk)

    personal = _make_plan(
        slug="personal-act-plan",
        delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT,
        input_type=Plan.InputType.EMAIL,
    )
    assert linked(personal, "just-an-account", product_type="account").usable
    assert linked(
        personal,
        "an-upgrade",
        product_type="upgrade_account",
        purchase_requirements={"customer_email": True},
    ).usable
    ready_made = linked(personal, "ready-made", access_type="ready_account")
    assert (ready_made.usable, ready_made.reasons) == (False, ("incompatible_delivery",))
    supplier_watch.verify_plan_link(ready_made.link.pk, user=owner_user)
    assert all(ev.usable for ev in _supply(personal).link_evals)

    ready = _make_plan(slug="ready-acct-plan", input_type=Plan.InputType.NONE)
    assert linked(ready, "an-account").usable
    asks = linked(ready, "asks-for-one", purchase_requirements={"customer_email": True})
    assert (asks.usable, asks.reasons) == (False, ("incompatible_delivery",))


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
    supplier_watch.add_plan_link(plan_a.pk, item.pk)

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

    margin = supplier_watch.evaluate_plan_margin(plan_a, cost=_supply(plan_a).cost, at=now)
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
    assert "ممکن است با ضرر یا حتی ۰ تومان فروخته شود" in body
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
        assert re.search(r">\s*آماده\s*<", body)
        assert "در انتظار تأیید" not in body
    adding = client.get(offer_url, {"add": "1", "plan_q": plan.product.name}).content.decode()
    assert plan.product.name in adding
    assert f'name="plan_id" value="{plan.pk}"' not in adding

    # The plan is another length now, and that waits for the operator's word on every page.
    SupplierItem.objects.filter(pk=item.pk).update(duration_days=30)
    Plan.objects.filter(pk=plan.pk).update(duration_days=60)
    for url in (detail_url, offers_url, offer_url):
        assert "در انتظار تأیید" in client.get(url).content.decode()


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

    # The lists read the supplier as it is now, not as it was when the plan was linked.
    ready = 'data-tone="done">آماده</span>'
    for facts, is_ready in (
        ({}, True),
        ({"available": 1}, True),
        ({"available": 0, "stock_status": "out_of_stock"}, False),
        ({"available": 5, "stock_status": "in_stock"}, True),
        ({"duration_days": 90}, False),
    ):
        SupplierItem.objects.filter(pk=item.pk).update(**{"available": 5, **facts})
        for url in (product_list_url, plan_list_url):
            assert (ready in client.get(url).content.decode()) is is_ready, facts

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
    _, item = _make_supplier_and_item(
        key="dash_sup", product_id="d1", available=0, stock_status="out_of_stock"
    )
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
    assert summary["stopped"] == 1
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
        watch_interval_minutes=15,
        hike_threshold_percent=3,
        drop_threshold_percent=5,
    )
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    english = client.get(watch_url, {"alerts": "unread"})
    assert english.status_code == 200
    assert "Alert on a 3% rise or 5% drop" in english.content.decode()


def test_home_the_list_of_plans_and_a_plans_page_agree_on_what_needs_attention(client, owner_user):
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan()
    supplier, offer = _make_supplier_and_item()
    supplier_watch.add_plan_link(plan.pk, offer.pk)
    client.force_login(owner_user)
    plan_url = reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])

    def attention() -> tuple[int, int, str]:
        supplier_watch.evaluate_periodic_watch_conditions()
        return (
            client.get(reverse("admin:index")).context["supply_watch"]["attention"],
            client.get(reverse("admin:catalog_product_supplier_watch")).context["attention_count"],
            client.get(plan_url).context["supply_tone"],
        )

    def received(hours_ago: int) -> None:
        when = timezone.now() - timedelta(hours=hours_ago)
        SupplierSnapshot.objects.filter(pk=supplier.pk).update(fetched_at=when)

    assert attention() == (0, 0, "done")
    # Two hours old is still up to date on every page; the panel's one limit is six.
    received(2)
    assert attention() == (0, 0, "done")
    received(7)
    assert attention() == (1, 1, "attention")
    # With another supplier to go to there is nothing left to do.
    _, backup = _make_supplier_and_item(key="backup", product_id="backup")
    spare = supplier_watch.add_plan_link(plan.pk, backup.pk)
    assert attention()[:2] == (0, 0)
    received(0)
    assert attention() == (0, 0, "done")
    # One more that waits for a word is a question to settle, whoever the plan is sold from.
    SupplierItem.objects.filter(pk=backup.pk).update(name="ChatGPT Plus 3M")
    assert attention()[:2] == (1, 1)
    supplier_watch.verify_plan_link(spare.pk, user=owner_user)
    assert attention() == (0, 0, "done")
    SupplierItem.objects.update(stock_status="out_of_stock", available=0)
    assert attention() == (1, 1, "problem")


def _schema(name: str) -> Any:
    target = [("catalog", name)]
    executor = MigrationExecutor(connection)
    executor.migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps


@pytest.mark.django_db(transaction=True)
def test_migration_0061_keeps_what_was_there_and_goes_back() -> None:
    before, after = "0060_supplier_watch", "0061_plan_follows_supplier"
    try:
        old = _schema(before)
        old.get_model("catalog", "SupplierSettings").objects.update_or_create(
            id=1,
            defaults={
                "usdt_rate_toman": 290_000,
                "watch_interval_minutes": 25,
                "watch_enabled": False,
            },
        )
        saved_at = old.get_model("catalog", "SupplierSettings").objects.get().updated_at
        category = old.get_model("catalog", "Category").objects.create(name="هوش", slug="mig")
        product = old.get_model("catalog", "Product").objects.create(
            category=category, name="Service", slug="mig-service"
        )
        plan = old.get_model("catalog", "Plan").objects.create(
            product=product,
            title="۱ ماهه",
            duration_days=30,
            cost_price=2_088_000,
            sale_price=3_500_000,
            stock_quantity=4,
        )
        old.get_model("catalog", "PlanWatchState").objects.create(
            plan=plan, supply_state="all_supply_oos", supply_episode_seq=3
        )

        new = _schema(after)
        settings_row = new.get_model("catalog", "SupplierSettings").objects.get()
        assert (settings_row.usdt_rate_toman, settings_row.watch_interval_minutes) == (290_000, 25)
        assert (settings_row.watch_enabled, settings_row.usdt_rate_at) == (True, saved_at)
        kept = new.get_model("catalog", "Plan").objects.get()
        assert (kept.cost_price, kept.stock_quantity, kept.supplier_stock) == (2_088_000, 4, None)
        state = new.get_model("catalog", "PlanWatchState").objects.get()
        assert (state.supply_state, state.supply_episode_seq) == ("all_supply_oos", 3)

        # The release before this one keeps writing while the new one takes over.
        snapshot = old.get_model("catalog", "SupplierSnapshot").objects.create(
            key="old-release", display_name="Old release", currency="USD"
        )
        found = new.get_model("catalog", "SupplierSnapshot").objects.get(pk=snapshot.pk)
        assert found.last_error_detail == ""
        old.get_model("catalog", "Plan").objects.filter(pk=plan.pk).update(sale_price=3_600_000)

        state.supply_state, state.accepted_cost = "stopped_for_loss", 3_000_000
        state.save()
        new.get_model("catalog", "Plan").objects.update(supplier_stock=0)
        back = _schema(before)
        state = back.get_model("catalog", "PlanWatchState").objects.get()
        assert state.supply_state == "primary_unusable_no_confirmed_backup"
        kept = back.get_model("catalog", "Plan").objects.get()
        assert (kept.sale_price, kept.stock_quantity) == (3_600_000, 4)
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.mark.django_db(transaction=True)
def test_migration_0060_reversible_round_trip() -> None:
    try:
        _schema("0059_reclassify_supplier_sections")
        row = (
            _schema("0060_supplier_watch")
            .get_model("catalog", "SupplierSettings")
            .objects.create(id=1)
        )
        row.refresh_from_db()
        assert (row.watch_enabled, row.watch_interval_minutes) == (False, 15)
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
