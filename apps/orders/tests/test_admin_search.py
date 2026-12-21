"""Finding things in the panel without scrolling."""

import json

import pytest
from django.urls import reverse

from apps.accounts.models import User
from apps.core.formatting import to_persian_digits
from apps.notifications.models import Notification
from apps.orders.services import OrderLine, place_order

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator(client):
    user = User.objects.create_superuser("finder@example.test")
    client.force_login(user)
    return user


def test_discount_products_are_picked_from_a_searchable_list(client, operator):
    body = client.get(reverse("admin:orders_discountcode_add")).content.decode()
    assert 'class="selectfilter"' in body and 'data-field-name="' in body


def test_notifications_are_found_by_order_number_or_recipient(client, operator, buyer, plan):
    other = User.objects.create_user("other@example.test")
    notes = {}
    for user in (buyer, other):
        order = place_order(user=user, lines=[OrderLine(plan, 1)])
        notes[user] = Notification.objects.create(
            order=order,
            dedupe_key=f"finder-{user.pk}",
            recipient=user.email,
            subject="s",
            text_body="t",
            html_body="h",
        )
    url = reverse("admin:notifications_notification_changelist")
    for term in (to_persian_digits(notes[buyer].order.order_number), buyer.email):
        found = list(client.get(url, {"q": term}).context["cl"].result_list)
        assert found == [notes[buyer]], term


def test_the_product_picker_speaks_persian(client, operator):
    catalog = client.get(reverse("admin:jsi18n")).content.decode()
    # The catalog is JSON inside JavaScript, so its Persian arrives escaped.
    assert json.dumps("Choose all %s") + ": " + json.dumps("افزودن همه‌ی %s") in catalog


def _staff_with(*codenames: str) -> User:
    from django.contrib.auth.models import Permission

    user = User.objects.create_user(phone="09123334455", is_staff=True)
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    return user


def test_order_search_uses_historical_snapshot_and_counts_multi_match_order_once(
    client, operator, buyer, plan
):
    from decimal import Decimal

    from apps.orders.models import OrderItem
    from apps.payments.models import Payment

    plan.product.name = "Old Snapshot Product"
    plan.product.save(update_fields=["name"])
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    first_item = order.items.get()
    first_item.status = OrderItem.Status.QUEUED
    first_item.save(update_fields=["status"])
    # Second matching item on the same order.
    second_item = OrderItem.objects.get(pk=first_item.pk)
    second_item.pk = None
    second_item.save()
    # Two payment attempts sharing a reference prefix on the same order.
    Payment.objects.create(
        order=order,
        method=Payment.Method.MANUAL,
        status=Payment.Status.FAILED,
        amount=order.total_amount,
        bank_ref="MULTIREF-01",
        matched_by=operator,
    )
    Payment.objects.create(
        order=order,
        method=Payment.Method.MANUAL,
        status=Payment.Status.VERIFIED,
        amount=order.total_amount,
        bank_ref="MULTIREF-02",
        matched_by=operator,
        verified_at=order.created_at,
    )
    # Rename live product after purchase: search must match the historical snapshot only.
    plan.product.name = "Renamed Live Product"
    plan.product.save(update_fields=["name"])

    url = reverse("admin:orders_order_changelist")
    snap_resp = client.get(url, {"q": "Old Snapshot Product"})
    assert list(snap_resp.context["cl"].result_list) == [order]
    assert snap_resp.context["queue_counts"]["queued"] == 1

    live_resp = client.get(url, {"q": "Renamed Live Product"})
    assert list(live_resp.context["cl"].result_list) == []
    assert live_resp.context["queue_counts"]["queued"] == 0

    ref_resp = client.get(url, {"q": "MULTIREF"})
    assert list(ref_resp.context["cl"].result_list) == [order]
    assert ref_resp.context["queue_counts"]["queued"] == 1
    assert Decimal(order.total_amount) > 0


def _paid_with_ref(buyer, operator, plan, bank_ref: str):
    from apps.payments.services import record_manual_payment

    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref=bank_ref
    )
    return order, list(order.items.order_by("pk"))


def test_order_search_enforces_payment_refund_customer_permissions_and_excludes_support_token(
    client, operator, buyer, plan
):
    from apps.orders.models import OrderSupportIdentifier
    from apps.orders.tests.test_paid_cancellation import cancel
    from apps.payments.models import Refund
    from apps.payments.tests.test_refund_execution import execute

    buyer.phone = "09127778899"
    buyer.telegram_username = "tg_order_buyer"
    buyer.telegram_id = 555666777
    buyer.save(update_fields=["phone", "telegram_username", "telegram_id"])
    plan.input_type, plan.telegram_required = "none", False
    plan.save(update_fields=["input_type", "telegram_required"])

    order, (item,) = _paid_with_ref(buyer, operator, plan, "PAYREF-9876")
    cancel(item, operator)
    execute(
        order,
        list(Refund.objects.filter(order_item=item)),
        operator,
        bank_ref="REFUND-5432",
        destination_last4="4321",
    )
    token = OrderSupportIdentifier.objects.get(order=order).support_token
    url = reverse("admin:orders_order_changelist")

    # Even the owner cannot search support_token over GET.
    assert list(client.get(url, {"q": token, "tab": "all"}).context["cl"].result_list) == []
    # Owner finds payment ref, refund ref, last4, phone, email, and Telegram.
    for term in (
        "PAYREF-9876",
        "REFUND-5432",
        "4321",
        "09127778899",
        "@tg_order_buyer",
        "555666777",
    ):
        found = list(client.get(url, {"q": term, "tab": "all"}).context["cl"].result_list)
        assert found == [order], term

    # Staff with only orders.view_order cannot search payments, refunds, or customer fields.
    orders_only = _staff_with("view_order")
    client.force_login(orders_only)
    assert list(
        client.get(url, {"q": str(order.order_number), "tab": "all"}).context["cl"].result_list
    ) == [order]
    for forbidden in ("PAYREF-9876", "REFUND-5432", "4321", "09127778899", "@tg_order_buyer"):
        found = list(client.get(url, {"q": forbidden, "tab": "all"}).context["cl"].result_list)
        assert found == [], forbidden

    # Adding payments.view_payment unlocks bank_ref only.
    from django.contrib.auth.models import Permission

    orders_only.user_permissions.add(Permission.objects.get(codename="view_payment"))
    assert list(client.get(url, {"q": "PAYREF-9876", "tab": "all"}).context["cl"].result_list) == [
        order
    ]
    assert list(client.get(url, {"q": "REFUND-5432", "tab": "all"}).context["cl"].result_list) == []
    assert (
        list(client.get(url, {"q": "@tg_order_buyer", "tab": "all"}).context["cl"].result_list)
        == []
    )


def test_payment_admin_is_readonly_and_permission_scoped(client, operator, buyer, plan):
    from django.contrib.auth.models import Permission

    buyer.phone = "09126665544"
    buyer.telegram_username = "pay_buyer_tg"
    buyer.save(update_fields=["phone", "telegram_username"])
    order, _items = _paid_with_ref(buyer, operator, plan, "BANK-PERM-77")
    payment = order.payments.get()
    url = reverse("admin:payments_payment_changelist")

    pay_only = _staff_with("view_payment")
    client.force_login(pay_only)
    resp = client.get(url)
    assert resp.status_code == 200
    body = resp.content.decode()
    assert reverse("admin:orders_order_change", args=[order.pk]) not in body
    assert reverse("admin:accounts_user_change", args=[buyer.pk]) not in body
    assert buyer.phone not in body
    assert list(client.get(url, {"q": "BANK-PERM-77"}).context["cl"].result_list) == [payment]
    assert list(client.get(url, {"q": str(order.order_number)}).context["cl"].result_list) == [
        payment
    ]
    assert list(client.get(url, {"q": buyer.phone}).context["cl"].result_list) == []
    assert list(client.get(url, {"q": "@pay_buyer_tg"}).context["cl"].result_list) == []
    assert client.get(reverse("admin:payments_payment_add")).status_code == 403

    # With order and user view permissions, links and customer search open up.
    pay_only.user_permissions.add(
        Permission.objects.get(codename="view_order"),
        Permission.objects.get(codename="view_user"),
    )
    full_body = client.get(url).content.decode()
    assert reverse("admin:orders_order_change", args=[order.pk]) in full_body
    assert reverse("admin:accounts_user_change", args=[buyer.pk]) in full_body
    assert list(client.get(url, {"q": buyer.phone}).context["cl"].result_list) == [payment]
    assert list(client.get(url, {"q": "@pay_buyer_tg"}).context["cl"].result_list) == [payment]


def test_user_admin_searches_telegram_username_and_id(client, operator):
    linked = User.objects.create_user(
        "linked@example.test",
        phone="09128881122",
        telegram_username="ali_premshop",
        telegram_id=998877665,
    )
    unlinked = User.objects.create_user("plain@example.test", phone="09128881133")
    url = reverse("admin:accounts_user_changelist")
    for term in ("@ali_premshop", "ali_premshop", "998877665", to_persian_digits(998877665)):
        assert list(client.get(url, {"q": term}).context["cl"].result_list) == [linked], term
    assert list(client.get(url, {"telegram": "yes"}).context["cl"].result_list) == [linked]
    assert unlinked in list(client.get(url, {"telegram": "no"}).context["cl"].result_list)


def test_palette_search_is_uncached_sql_limited_permission_checked_and_marks_private(
    client, operator, buyer, plan
):
    from decimal import Decimal

    from apps.catalog.models import Category, Product, SupplierItem, SupplierSnapshot
    from apps.core.admin_site import PALETTE_MODEL_LIMIT
    from apps.orders.models import OrderSupportIdentifier

    search_url = reverse("admin:search")
    # 1. Uncached: search before creating order, then immediately after.
    first_empty = client.get(search_url, {"s": "FRESH-REF-991"}).content.decode()
    assert "FRESH-REF-991" not in first_empty
    order, _items = _paid_with_ref(buyer, operator, plan, "FRESH-REF-991")
    payment = order.payments.get()
    fresh_hit = client.get(search_url, {"s": "FRESH-REF-991"}).content.decode()
    assert "FRESH-REF-991" in fresh_hit
    assert 'data-no-history="1"' in fresh_hit

    # 2. SQL limit per model.
    cat = Category.objects.create(name="ابزار", slug="tools-limit")
    for idx in range(PALETTE_MODEL_LIMIT + 4):
        Product.objects.create(category=cat, name=f"LimitProd {idx}", slug=f"limit-prod-{idx}")
    limited_resp = client.get(search_url, {"s": "LimitProd"})
    product_results = [
        item for item in limited_resp.context["results"] if "LimitProd" in item.title
    ]
    assert len(product_results) == PALETTE_MODEL_LIMIT

    # 3. Support token never matches over GET, but surfaces POST lookup shortcut.
    token = OrderSupportIdentifier.objects.get(order=order).support_token
    sup_body = client.get(search_url, {"s": token}).content.decode()
    assert reverse("admin:orders_order_support_lookup") in sup_body
    assert reverse("admin:orders_order_change", args=[order.pk]) not in sup_body

    # 4. Supplier offer shortcut is owner-only; payment-only staff gets payment link, not order link.
    snap = SupplierSnapshot.objects.create(key="palette_sup", display_name="Palette Sup")
    SupplierItem.objects.create(
        supplier=snap,
        product_id="PAL-ITEM-1",
        name="Palette Offer Alpha",
        price_amount=Decimal("4.50"),
        usd_equivalent_price=Decimal("4.50"),
    )
    assert "Palette Offer Alpha" in client.get(search_url, {"s": "Palette Offer"}).content.decode()

    pay_only = _staff_with("view_payment")
    client.force_login(pay_only)
    staff_pay = client.get(search_url, {"s": "FRESH-REF-991"}).content.decode()
    assert reverse("admin:payments_payment_change", args=[payment.pk]) in staff_pay
    assert reverse("admin:orders_order_change", args=[order.pk]) not in staff_pay
    assert (
        "Palette Offer Alpha" not in client.get(search_url, {"s": "Palette Offer"}).content.decode()
    )
    assert (
        reverse("admin:orders_order_support_lookup")
        not in client.get(search_url, {"s": "پشتیبانی"}).content.decode()
    )
