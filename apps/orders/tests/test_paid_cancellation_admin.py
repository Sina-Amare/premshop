from datetime import timedelta

import pytest
import time_machine
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Product
from apps.core.formatting import format_jalali, format_toman
from apps.orders.tests.test_delivery import delivery_url, queued
from apps.orders.tests.test_input_clock import event_id
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import REASON, warn
from apps.orders.tests.test_replacement import claim, delivered
from apps.payments.models import Refund

pytestmark = pytest.mark.django_db(transaction=True)


def cancel_url(item):
    return reverse("admin:orders_order_item_action", args=[item.order_id, item.pk, "cancel"])


def signed_in(user, **options):
    client = Client(**options)
    client.force_login(user)
    return client


def post_cancel(client, item, reason="supply_failure", **changes):
    data = {"expected_event_id": event_id(item), "reason": reason, "note": REASON}
    return client.post(cancel_url(item), {**data, **changes})


def offered(body):
    return [
        r for r in ("supply_failure", "input_timeout", "warranty_refund") if f'value="{r}"' in body
    ]


def clerk(*codenames):
    user = User.objects.create_user("clerk@example.test", is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return user


def test_a_queued_items_page_offers_a_supply_failure_refund_of_its_paid_amount(
    buyer, plan, operator
):
    _, item = queued(buyer, plan, operator)
    body = signed_in(operator).get(delivery_url(item)).content.decode()
    assert cancel_url(item) in body and offered(body) == ["supply_failure"]
    # The button that cancels says what it will owe.
    assert f"لغو و ثبت بازپرداخت {format_toman(200000)}</button>" in body


def test_a_waiting_item_offers_missing_details_only_from_day_21(buyer, plan, operator):
    _, item = queued(buyer, plan, operator, telegram=True)

    def offers(days):
        with time_machine.travel(item.created_at + timedelta(days=days)):
            return offered(signed_in(operator).get(delivery_url(item)).content.decode())

    assert offers(0) == ["supply_failure"]
    assert offers(22) == ["supply_failure"]  # the final warning has not gone yet
    warn(item)
    assert offers(22) == ["supply_failure", "input_timeout"]


def test_a_claim_offers_its_refund_inside_the_warranty_only(buyer, plan, operator):
    Product.objects.filter(pk=plan.product_id).update(warranty="none")
    _, item = delivered(buyer, plan, operator, expires_at=timezone.localdate() + timedelta(days=30))
    claim(item, operator, reason="stopped_early")
    body = signed_in(operator).get(delivery_url(item)).content.decode()
    assert cancel_url(item) not in body and offered(body) == []
    assert "پس از پایان گارانتی" in body


def test_a_claims_refund_shows_the_products_own_exception_beside_the_amount(buyer, plan, operator):
    """A product may be replaced only: the operator reads that before a cancellation that
    cannot be undone. An item never delivered is refunded whatever the product says."""
    note = "این محصول فقط گارانتی تعویض دارد و بازگشت وجه ندارد."
    Product.objects.filter(pk=plan.product_id).update(refund_note=note)
    _, item = delivered(buyer, plan, operator, expires_at=timezone.localdate() + timedelta(days=30))
    claim(item, operator, reason="stopped_early")
    client = signed_in(operator)
    body = client.get(delivery_url(item)).content.decode()
    assert note in body.split(f'action="{cancel_url(item)}"')[1].split("</form>")[0]
    _, waiting = queued(buyer, plan, operator)
    body = client.get(delivery_url(waiting)).content.decode()
    assert note not in body.split(f'action="{cancel_url(waiting)}"')[1].split("</form>")[0]


def test_a_delivered_item_without_a_claim_has_no_cancel_form(buyer, plan, operator):
    _, item = delivered(buyer, plan, operator)
    body = signed_in(operator).get(delivery_url(item), follow=True).content.decode()
    assert "این محصول تحویل داده شده است." in body and cancel_url(item) not in body


def test_cancelling_lists_the_owed_refund_on_the_order_page(buyer, plan, operator):
    order, item = queued(buyer, plan, operator)
    client = signed_in(operator)
    response = post_cancel(client, item)
    detail = reverse("admin:orders_order_change", args=[order.pk])
    assert response.status_code == 302
    assert response["Location"] == f"{detail}?item={item.pk}"
    body = client.get(detail).content.decode()
    assert f"واریز بازپرداخت {format_toman(200000)}" in body
    assert "در انتظار واریز" in body
    assert Refund.objects.get().order_item_id == item.pk


def test_a_refused_cancellation_explains_itself_and_writes_nothing(buyer, plan, operator):
    _, item = queued(buyer, plan, operator, telegram=True)
    response = post_cancel(signed_in(operator), item, "input_timeout")
    day = format_jalali(timezone.localdate() + timedelta(days=20))
    assert response.status_code == 400 and f"تا پایان {day}" in response.content.decode()
    item.refresh_from_db()
    assert item.status == "AWAITING_INPUT" and not Refund.objects.exists()


def test_staff_who_may_not_record_refunds_see_no_form_and_cannot_post(buyer, plan, operator):
    _, item = queued(buyer, plan, operator)
    client = signed_in(clerk("view_order", "change_order", "change_orderitem"))
    assert cancel_url(item) not in client.get(delivery_url(item)).content.decode()
    assert post_cancel(client, item).status_code == 403
    assert not Refund.objects.exists()


def test_the_order_page_offers_cancelling_only_to_staff_who_may_record_refunds(
    buyer, plan, operator
):
    order, item = queued(buyer, plan, operator, telegram=True)
    page = reverse("admin:orders_order_change", args=[order.pk])
    link = f'action="{cancel_url(item)}"'
    assert link in signed_in(operator).get(page).content.decode()
    user = clerk("view_order", "change_order", "change_orderitem")
    assert link not in signed_in(user).get(page).content.decode()
    user.user_permissions.add(Permission.objects.get(codename="add_refund"))
    assert link in signed_in(User.objects.get(pk=user.pk)).get(page).content.decode()


def test_a_cancellation_without_its_csrf_token_is_refused(buyer, plan, operator):
    _, item = queued(buyer, plan, operator)
    response = post_cancel(signed_in(operator, enforce_csrf_checks=True), item)
    assert response.status_code == 403 and not Refund.objects.exists()


def test_the_order_page_holds_the_cancel_form_of_a_waiting_item_closed(buyer, plan, operator):
    order, item = queued(buyer, plan, operator, telegram=True)
    page = signed_in(operator).get(reverse("admin:orders_order_change", args=[order.pk]))
    before, form = page.content.decode().split(f'action="{cancel_url(item)}"')
    assert before.rsplit("<details", 1)[1].startswith(' name="order-turn">')
    assert 'name="reason" value="supply_failure"' in form.split("</form>", 1)[0]
