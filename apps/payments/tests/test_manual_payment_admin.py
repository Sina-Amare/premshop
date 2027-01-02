from datetime import timedelta
from decimal import Decimal

import pytest
from django.conf import settings
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Plan, PlanWatchState
from apps.core.formatting import panel_moment, panel_toman, to_persian_digits
from apps.core.middleware import PANEL_CSRF_COOKIE
from apps.orders.models import DiscountCode, Order
from apps.orders.services import (
    OrderLine,
    cancel_unpaid_order,
    expire_unpaid_orders,
    place_order,
)
from apps.payments.models import Payment
from apps.payments.services import record_manual_payment

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator():
    return User.objects.create_superuser("operator@example.test")


@pytest.fixture
def order(buyer, plan):
    return place_order(user=buyer, lines=[OrderLine(plan, 1)])


def url(order):
    return reverse("admin:orders_order_record_manual_payment", args=[order.pk])


def test_paid_order_has_no_payment_action(client, order, operator):
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="ref"
    )
    client.force_login(operator)
    response = client.get(reverse("admin:orders_order_change", args=[order.pk]))
    assert f'href="{url(order)}"' not in response.content.decode()


def test_form_get_does_not_write_and_csrf_is_required(order, operator):
    client = Client(enforce_csrf_checks=True)
    client.force_login(operator)
    response = client.get(url(order))
    assert response.status_code == 200
    assert "no-store" in response["Cache-Control"]
    assert 'name="amount"' in response.content.decode()
    assert 'name="bank_ref"' in response.content.decode()
    assert not Payment.objects.exists()
    data = {"amount": "200000", "bank_ref": "private-bank-reference"}
    assert client.post(url(order), data).status_code == 403
    data["csrfmiddlewaretoken"] = client.cookies[PANEL_CSRF_COOKIE].value
    assert client.post(url(order), data).status_code == 302
    assert Payment.objects.get().bank_ref == "private-bank-reference"


@pytest.mark.parametrize(
    "state,allowed",
    [
        ("unpaid", True),
        ("paid", False),
        ("overdue", True),
        ("expired", True),
        ("cancelled", False),
        ("cancelled_by_customer", True),
        ("telegram", True),
        ("missing_input", False),
        ("lost_input", False),
        ("unknown", False),
        ("created_payment", False),
        ("initiated_payment", False),
        ("empty", False),
        ("queued", False),
        ("invalid_hours", False),
    ],
)
def test_payment_action_and_service_share_eligibility(client, order, operator, state, allowed):
    from django.core.exceptions import ValidationError

    from apps.orders.services import can_pay_order

    if state == "paid":
        record_manual_payment(
            order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="ref"
        )
    elif state in {"overdue", "expired"}:
        Order.objects.filter(pk=order.pk).update(
            unpaid_expires_at=timezone.now() - timedelta(seconds=1)
        )
        if state == "expired":
            assert expire_unpaid_orders() == 1
    elif state == "cancelled":
        cancel_unpaid_order(order_id=order.pk, actor=operator, note="لغو آزمایشی")
    elif state == "cancelled_by_customer":
        cancel_unpaid_order(order_id=order.pk, actor=order.user)
    elif state in {"created_payment", "initiated_payment"}:
        Payment.objects.create(
            order=order,
            method="gateway",
            amount=order.total_amount,
            status="created" if state == "created_payment" else "initiated",
        )
    elif state == "empty":
        order = Order.objects.create(user=order.user, subtotal=0, total_amount=0)
    elif state == "queued":
        order.items.update(status="QUEUED")
    elif state != "unpaid":
        item = order.items.get()
        facts = item.product_snapshot.copy()
        if state == "telegram":
            facts["telegram_required"] = True
        elif state in {"missing_input", "lost_input"}:
            facts.update(input_type="email", requires_customer_input=True)
            if state == "lost_input":
                item.input_received_at = timezone.now()
        elif state == "invalid_hours":
            facts["delivery_hours"] = 0
        else:
            facts.pop("telegram_required")
        item.product_snapshot = facts
        item.save(update_fields=["product_snapshot", "input_received_at"])
    order.refresh_from_db()
    assert can_pay_order(order) is allowed
    client.force_login(operator)
    detail = client.get(reverse("admin:orders_order_change", args=[order.pk]))
    action_url = url(order)
    # The form itself where the payment is what waits, and for a closed order the way to it.
    body = detail.content.decode()
    assert (f'href="{action_url}#due-title"' in body or f'action="{action_url}"' in body) is allowed
    before = list(order.items.values_list("status", "paid_at", "due_at"))
    if allowed:
        assert (
            client.post(action_url, {"amount": order.total_amount, "bank_ref": "new"}).status_code
            == 302
        )
    elif state != "paid":
        with pytest.raises(ValidationError):
            record_manual_payment(
                order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="new"
            )
        assert list(order.items.values_list("status", "paid_at", "due_at")) == before


@pytest.mark.parametrize("state", ["paid", "cancelled"])
def test_the_payment_page_of_an_order_that_cannot_be_paid_says_so_instead_of_a_form(
    client, order, operator, state
):
    if state == "paid":
        record_manual_payment(
            order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="ref"
        )
    else:
        cancel_unpaid_order(order_id=order.pk, actor=operator, note="لغو آزمایشی")
    client.force_login(operator)
    body = client.get(url(order), follow=True).content.decode()
    assert "دیگر نمی‌توانید برای این سفارش پرداخت ثبت کنید." in body
    assert 'name="bank_ref"' not in body and 'name="amount"' not in body


@pytest.mark.parametrize("telegram_required", [False, True])
def test_the_payment_page_explains_when_deleted_details_block_a_late_payment(
    client, buyer, plan, operator, telegram_required
):
    from apps.orders.services import delete_expired_details

    plan.input_type, plan.max_quantity, plan.telegram_required = "email", 1, telegram_required
    plan.save()
    order = place_order(user=buyer, lines=[OrderLine(plan, 1, "target@example.test")])
    cancel_unpaid_order(order_id=order.pk, actor=buyer)
    assert delete_expired_details(timezone.localdate() + timedelta(days=30)) == 1
    client.force_login(operator)

    body = client.get(url(order), follow=True).content.decode()
    assert "۳۰ روز" in body and "حذف شده" in body and "سفارش جدید" in body
    assert 'name="bank_ref"' not in body and 'name="amount"' not in body

    post = client.post(url(order), {"amount": order.total_amount, "bank_ref": "late-ref"})
    assert post.status_code == 400
    assert "۳۰ روز" in post.content.decode() and "سفارش جدید" in post.content.decode()

    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    en_body = client.get(url(order), follow=True).content.decode()
    assert "30 days" in en_body and "new order" in en_body


SHORT = "برای این سفارش کافی نیست."


def expire(order):
    Order.objects.filter(pk=order.pk).update(unpaid_expires_at=timezone.now())
    assert expire_unpaid_orders() == 1


def test_the_payment_page_of_an_expired_order_says_what_has_changed_since(
    client, buyer, plan, operator
):
    client.force_login(operator)
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=1)
    plan.refresh_from_db()
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    reopens, newer_order = "این سفارش به‌موقع پرداخت نشد و لغو شد", "این مشتری بعداً"
    # It holds the last unit itself, so nothing is short.
    body = client.get(url(order)).content.decode()
    assert reopens not in body and SHORT not in body

    expire(order)
    other = User.objects.create_user("other@example.test")
    place_order(user=other, lines=[OrderLine(plan, 1)])
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=2)
    body = client.get(url(order)).content.decode()
    assert reopens in body and SHORT not in body and newer_order not in body

    # The site offers such a customer a new order, so the same money can stand behind either.
    plan.refresh_from_db()
    newer = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=0)
    body = client.get(url(order)).content.decode()
    assert SHORT in body
    assert f"سفارش {to_persian_digits(newer.order_number)} را هم ثبت کرده است" in body
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    body = client.get(url(order)).content.decode()
    assert f"also placed order {newer.order_number}" in body
    assert "was cancelled when its payment deadline passed" in body


def test_the_payment_page_says_when_the_customer_cancelled_the_order(client, order, operator):
    cancel_unpaid_order(order_id=order.pk, actor=order.user)
    client.force_login(operator)
    body = client.get(url(order)).content.decode()
    assert "مشتری این سفارش را پیش از ثبت پرداخت لغو کرد." in body
    assert "به‌موقع پرداخت نشد" not in body


def test_the_payment_page_says_what_an_old_order_is_still_sold_for(client, buyer, plan, operator):
    code = DiscountCode.objects.create(code="ONCE", kind="fixed", value=100, max_uses=1)
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)], discount_code="ONCE")
    client.force_login(operator)
    price, cost, discount = "با قیمت امروز", "قیمت تأمین", "این مشتری دیگر نمی‌تواند از کد تخفیف"

    def notes():
        body = client.get(url(order)).content.decode()
        assert f"<dt>زمان ثبت</dt><dd>{panel_moment(order.created_at)}" in body
        return body.split('id="due-title"', 1)[1].split('<dl class="order-facts"', 1)[0]

    assert not any(note in notes() for note in (price, cost, discount))

    cancel_unpaid_order(order_id=order.pk, actor=buyer)
    assert not any(note in notes() for note in (price, cost, discount))

    # Dearer since, for the customer and for the shop, and the code went to somebody else.
    other = User.objects.create_user("other@example.test")
    place_order(user=other, lines=[OrderLine(plan, 1)], discount_code="ONCE")
    Plan.objects.filter(pk=plan.pk).update(
        sale_price=order.subtotal * 3, cost_price=order.subtotal * 2
    )
    body = notes()
    assert all(note in body for note in (price, cost, discount))
    assert panel_toman(order.subtotal * 3) in body and code.code in body


@pytest.mark.parametrize(
    "own, suppliers, state, short",
    [
        (1, None, None, True),
        (2, None, None, False),
        (None, 1, "primary_usable", True),
        (5, 0, "all_supply_oos", True),
        # Stopped for its cost, not for want of stock: the note about the price says that.
        (None, 0, "stopped_for_loss", False),
    ],
)
def test_a_late_payment_warns_when_two_units_are_no_longer_there(
    client, buyer, plan, operator, own, suppliers, state, short
):
    order = place_order(user=buyer, lines=[OrderLine(plan, 2)])
    client.force_login(operator)
    # Opened in time, and saved after the order was cancelled and its units were sold.
    assert SHORT not in client.get(url(order)).content.decode()
    expire(order)
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=own, supplier_stock=suppliers)
    if state:
        PlanWatchState.objects.update_or_create(plan=plan, defaults={"supply_state": state})
    assert (SHORT in client.get(url(order)).content.decode()) is short
    response = client.post(
        url(order), {"amount": order.total_amount, "bank_ref": "ref"}, follow=True
    )
    said = " ".join(str(message) for message in response.context["messages"])
    assert "پرداخت ثبت شد." in said and (SHORT in said) is short


@pytest.mark.parametrize(
    "hours, suppliers, state, short",
    [
        (1, 0, "all_supply_oos", False),
        (3, 1, "primary_usable", True),
        (3, 2, "primary_usable", False),
        (3, None, "primary_usable", False),
        (3, 0, "stopped_for_loss", False),
    ],
)
def test_a_payment_after_the_suppliers_two_hours_warns_when_its_units_are_gone(
    client, buyer, plan, operator, hours, suppliers, state, short
):
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=2)
    plan.refresh_from_db()
    order = place_order(user=buyer, lines=[OrderLine(plan, 2)])
    Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(hours=hours))
    # Its own two units of the shop's stock are kept for it, so only the supplier can be short.
    Plan.objects.filter(pk=plan.pk).update(supplier_stock=suppliers)
    PlanWatchState.objects.update_or_create(plan=plan, defaults={"supply_state": state})
    client.force_login(operator)
    body = client.get(url(order)).content.decode()
    assert (SHORT in body) is short
    assert "این سفارش به‌موقع پرداخت نشد و لغو شد" not in body
    response = client.post(
        url(order), {"amount": order.total_amount, "bank_ref": "ref"}, follow=True
    )
    said = " ".join(str(message) for message in response.context["messages"])
    assert "پرداخت ثبت شد." in said and (SHORT in said) is short


@pytest.mark.parametrize("typed", ["۲۰۰,۰۰۰", "200,000", "۲۰۰٬۰۰۰", "۲۰۰،۰۰۰", " 200 000 "])
def test_amount_accepts_the_grouping_the_page_shows(client, order, operator, typed):
    client.force_login(operator)
    response = client.post(url(order), {"amount": typed, "bank_ref": "ref"})
    assert response.status_code == 302
    assert Payment.objects.get().amount == Decimal("200000")


@pytest.mark.parametrize(
    "amount,reference",
    [("199999", "ref"), ("200000.1", "ref"), ("200.000", "ref"), ("200000", ""), ("0", "ref")],
)
def test_form_errors_preserve_data_and_do_not_confirm(client, order, operator, amount, reference):
    client.force_login(operator)
    response = client.post(url(order), {"amount": amount, "bank_ref": reference})
    assert response.status_code == 400 and response.context["form"].errors
    assert response.context["form"].data["amount"] == amount
    assert not Payment.objects.exists()
    assert order.items.get().status == "PENDING_PAYMENT"


def test_customer_sees_queue_without_reference_on_any_public_projection(
    client, order, operator, buyer
):
    reference = "private-bank-reference-unique"
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=Decimal("200000"), bank_ref=reference
    )
    client.force_login(operator)
    detail = reverse("admin:orders_order_change", args=[order.pk])
    assert reference in client.get(detail).content.decode()
    client.logout()
    client.force_login(buyer)
    for name, args in (
        ("order-detail", [order.order_number]),
        ("order-list", []),
        ("order-tracking", [order.tracking_token]),
        ("order-invoice", [order.order_number]),
    ):
        response = client.get(reverse(name, args=args))
        assert response.status_code == 200
        assert reference not in response.content.decode()
        if name == "order-detail":
            assert "در حال آماده‌سازی" in response.content.decode()
            assert "پرداخت آنلاین هنوز فعال نیست" not in response.content.decode()
    assert client.get(url(order)).status_code == 302


def test_unpermitted_staff_cannot_confirm_or_view_bank_reference(client, order, operator):
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=Decimal("200000"), bank_ref="private-ref"
    )
    staff = User.objects.create_user("viewer@example.test", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_order"))
    staff.user_permissions.add(Permission.objects.get(codename="view_orderitem"))
    client.force_login(staff)
    assert client.get(url(order)).status_code == 403
    assert client.post(url(order), {"amount": "200000", "bank_ref": "other"}).status_code == 403
    detail = client.get(reverse("admin:orders_order_change", args=[order.pk]))
    assert detail.status_code == 200 and "private-ref" not in detail.content.decode()


def test_payment_form_and_mismatch_follow_panel_language(client, order, operator):
    client.force_login(operator)
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    response = client.get(url(order))
    assert "Amount received (toman)" in response.content.decode()
    assert "Bank reference" in response.content.decode()
    response = client.post(url(order), {"amount": "1", "bank_ref": "ref"})
    assert response.status_code == 400
    assert (
        "The amount received must equal the final amount of the order." in response.content.decode()
    )


def test_a_refused_payment_form_says_so_in_persian_at_the_top(client, order, operator):
    client.force_login(operator)
    response = client.post(url(order), {"amount": "0", "bank_ref": ""})
    body = response.content.decode()
    assert response.status_code == 400
    assert response.context["form"].errors["amount"] == ["عددی بزرگ‌تر از صفر وارد کنید."]
    assert 'role="alert"' in body and "موارد مشخص‌شده در فرم را اصلاح کنید." in body
