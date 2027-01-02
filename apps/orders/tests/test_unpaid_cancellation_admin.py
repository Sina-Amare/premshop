"""The shop's own cancellation of an order nobody has paid for, from the order page."""

from datetime import timedelta

import pytest
from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Plan
from apps.core.formatting import format_toman
from apps.notifications.models import Notification
from apps.orders.models import Order, OrderItemEvent
from apps.orders.services import OrderLine, can_pay_order, cancel_unpaid_order, place_order
from apps.orders.tests.test_paid_cancellation_admin import clerk, signed_in
from apps.payments.services import record_manual_payment

pytestmark = pytest.mark.django_db(transaction=True)

NOTE = "مشتری در تلگرام خواست لغو شود."


@pytest.fixture
def operator():
    return clerk("view_order", "change_order", "change_orderitem")


@pytest.fixture
def order(buyer, plan):
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=2)
    return place_order(user=buyer, lines=[OrderLine(plan, 2)])


def url(order):
    return reverse("admin:orders_order_cancel_unpaid", args=[order.pk])


def page(order):
    return reverse("admin:orders_order_change", args=[order.pk])


def states(order):
    return set(order.items.values_list("status", "cancel_reason"))


@pytest.mark.parametrize("missing", ["change_order", "change_orderitem"])
def test_the_service_refuses_staff_who_may_not_change_orders(order, missing):
    rights = {"view_order", "change_order", "change_orderitem"} - {missing}
    helper = clerk(*rights)
    with pytest.raises(PermissionDenied):
        cancel_unpaid_order(order_id=order.pk, actor=helper, note=NOTE)
    assert states(order) == {("PENDING_PAYMENT", None)}
    # A right taken away since the account signed in counts at once.
    helper.user_permissions.add(Permission.objects.get(codename=missing))
    trusted = User.objects.get(pk=helper.pk)
    assert trusted.has_perm(f"orders.{missing}")
    helper.user_permissions.clear()
    with pytest.raises(PermissionDenied):
        cancel_unpaid_order(order_id=order.pk, actor=trusted, note=NOTE)


def test_staff_cancel_an_order_of_their_own_as_its_customer(plan):
    helper = clerk("view_order")
    order = place_order(user=helper, lines=[OrderLine(plan, 1)])
    with pytest.raises(PermissionDenied):
        cancel_unpaid_order(order_id=order.pk, actor=helper, note=NOTE)
    cancel_unpaid_order(order_id=order.pk, actor=helper)
    assert states(order) == {("CANCELLED", "customer_before_payment")}


def test_the_order_page_leads_to_the_cancellation_and_it_is_recorded(order, operator, plan):
    client = signed_in(operator)
    held = client.get(page(order)).content.decode()
    assert '<details id="cancel-order"><summary>لغو این سفارش</summary>' in held
    assert f'action="{url(order)}"' in held
    # The address it had of its own opens the same page with the form open.
    form = client.get(url(order))
    assert '<details id="cancel-order" open>' in form.content.decode()
    body = form.content.decode()
    assert form.status_code == 200 and "no-store" in form["Cache-Control"]
    assert order.user.email in body and format_toman(order.total_amount) in body
    # What the shop cancels can never be paid, unlike what its customer cancelled.
    assert "دیگر نمی‌توانید برای این سفارش پرداخت ثبت کنید" in body
    assert states(order) == {("PENDING_PAYMENT", None)}

    response = client.post(url(order), {"note": f"  {NOTE}  "}, follow=True)
    assert response.redirect_chain == [(page(order), 302)]
    body = response.content.decode()
    assert "سفارش لغو شد." in body and NOTE in body
    order.refresh_from_db()
    assert states(order) == {("CANCELLED", "operator")} and not can_pay_order(order)
    assert Plan.objects.get(pk=plan.pk).stock_quantity == 2
    events = OrderItemEvent.objects.filter(order_item__order=order, to_status="CANCELLED")
    assert set(events.values_list("actor", "actor_user", "note")) == {
        ("operator", operator.pk, NOTE)
    }
    assert Notification.objects.get(template_name="item_cancelled").order_id == order.pk


def test_a_cancellation_without_a_reason_says_so_at_its_box(order, operator):
    response = signed_in(operator).post(url(order), {"note": "   "})
    body = response.content.decode()
    assert response.status_code == 400 and "دلیل لغو را بنویسید." in body
    assert 'aria-invalid="true"' in body and "data-focus-on-load" in body
    assert states(order) == {("PENDING_PAYMENT", None)}


def test_an_order_closed_meanwhile_keeps_its_own_reason(order, operator):
    client = signed_in(operator)
    cancel_unpaid_order(order_id=order.pk, actor=order.user)
    assert "این سفارش قبلاً لغو شده است." in client.get(url(order), follow=True).content.decode()
    response = client.post(url(order), {"note": NOTE})
    assert response.status_code == 400
    assert "این سفارش قبلاً لغو شده است." in response.content.decode()
    assert states(order) == {("CANCELLED", "customer_before_payment")}
    assert url(order) not in client.get(page(order)).content.decode()
    with pytest.raises(ValidationError, match="قبلاً لغو شده"):
        cancel_unpaid_order(order_id=order.pk, actor=operator, note=NOTE)


def test_a_paid_order_is_not_cancelled_here(order, operator):
    record_manual_payment(
        order_id=order.pk,
        actor=User.objects.create_superuser("owner@example.test"),
        amount=order.total_amount,
        bank_ref="ref",
    )
    client = signed_in(operator)
    assert url(order) not in client.get(page(order)).content.decode()
    for response in (client.get(url(order), follow=True), client.post(url(order), {"note": NOTE})):
        assert "فقط سفارش‌های در انتظار پرداخت" in response.content.decode()
    assert states(order) == {("QUEUED", None)}


def test_an_order_past_its_deadline_is_left_to_the_minute_check(order, operator):
    Order.objects.filter(pk=order.pk).update(unpaid_expires_at=timezone.now() - timedelta(1))
    assert url(order) not in signed_in(operator).get(page(order)).content.decode()


@pytest.mark.parametrize("missing", ["change_order", "change_orderitem"])
def test_the_page_needs_the_same_rights(order, missing):
    client = signed_in(clerk(*({"view_order", "change_order", "change_orderitem"} - {missing})))
    assert client.get(url(order)).status_code == 403
    assert client.post(url(order), {"note": NOTE}).status_code == 403
    assert url(order) not in client.get(page(order)).content.decode()
    assert states(order) == {("PENDING_PAYMENT", None)}


def test_a_cancellation_needs_its_csrf_token(order, operator):
    client = signed_in(operator, enforce_csrf_checks=True)
    assert client.post(url(order), {"note": NOTE}).status_code == 403
    assert states(order) == {("PENDING_PAYMENT", None)}


def test_the_page_reads_in_english(order, operator):
    client = signed_in(operator)
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    assert ">Cancel the order</button>" in client.get(page(order)).content.decode()
    body = client.post(url(order), {"note": ""}).content.decode()
    assert "Write the cancellation reason." in body
    assert "no payment can be recorded on this order after it" in body
