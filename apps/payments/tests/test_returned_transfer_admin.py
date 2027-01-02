"""The owner's page for a refund the bank sent back."""

import re
from datetime import timedelta

import pytest
import time_machine
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.core.formatting import format_jalali, input_jalali, panel_jalali, to_panel_digits
from apps.orders.tests.test_input_clock import event_id
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation_admin import signed_in
from apps.payments.models import Refund, ReturnedTransfer
from apps.payments.tests.test_refund_admin import post_data
from apps.payments.tests.test_refund_execution import execute
from apps.payments.tests.test_returned_transfer import back, owe

pytestmark = pytest.mark.django_db(transaction=True)


def url(refund):
    order_id = refund.order_item.order_id
    return reverse("admin:orders_order_return_transfer", args=[order_id, refund.pk])


def page(order):
    return reverse("admin:orders_order_change", args=[order.pk])


def facts(refund, day=None):
    return {
        "returned_on": input_jalali(day or timezone.localdate()),
        "expected_event_id": event_id(refund.order_item),
    }


def words(answer):
    return re.sub(r"\s+", " ", answer.content.decode())


def test_the_page_says_which_transfer_then_the_press_makes_it_owed_again(buyer, plan, operator):
    order, refunds = owe(buyer, plan, operator, 3)
    execute(order, refunds[:2], operator, bank_ref="TR-1")
    execute(order, refunds[2:], operator, bank_ref="TR-2")
    client = signed_in(operator)
    body = client.get(page(order)).content.decode()
    # One control for each transfer, not for each product.
    assert [url(row) in body for row in refunds] == [False, True, True]
    body = words(client.get(url(refunds[1])))
    for fact in ("۴۰۰,۰۰۰ تومان", "TR-1", "۶۰۳۷", "buyer@example.test"):
        assert fact in body, fact
    assert Refund.objects.filter(status="executed").count() == 3  # looking changes nothing
    answer = client.post(url(refunds[1]), facts(refunds[1]), follow=True)
    assert answer.redirect_chain[0][0].startswith(page(order))
    body = words(answer)
    assert "برگشت واریز ثبت شد." in body
    # The order's page: both transfers of the past, the money owed again and the way to send it.
    assert body.count("برگشته از بانک") == 2 and body.count("TR-1") == 2
    assert f"تاریخ برگشت پول: {panel_jalali(timezone.localdate())}" in body
    # One press, one row of the history, that names both products.
    (row,) = re.findall(
        r"<li [^>]*>(?:(?!</li>).)*بانک پول را به حساب فروشگاه برگرداند.*?</li>", body
    )
    assert "محصول ۱" in row and "محصول ۲" in row and "محصول ۳" not in row
    assert reverse("admin:orders_order_execute_refunds", args=[order.pk]) in body
    assert url(refunds[1]) not in body and url(refunds[2]) in body


@pytest.mark.parametrize("day", ["", "1405/13/40", "future", "early"])
def test_a_wrong_day_is_said_in_its_box_and_changes_nothing(buyer, plan, operator, day):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator)
    moved = {"future": timedelta(days=1), "early": timedelta(days=-1)}
    data = facts(refund)
    data["returned_on"] = input_jalali(timezone.localdate() + moved[day]) if day in moved else day
    answer = signed_in(operator).post(url(refund), data)
    assert answer.status_code == 400
    [box] = re.findall(r'<input[^>]*id="id_returned_on"[^>]*>', words(answer))
    assert 'aria-invalid="true"' in box
    assert not ReturnedTransfer.objects.exists()


def test_a_second_press_is_told_it_was_done(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator)
    client, data = signed_in(operator), facts(refund)
    client.post(url(refund), data)
    answer = client.post(url(refund), data)
    assert answer.status_code == 400 and "برگشت این واریز قبلاً ثبت شده است." in words(answer)
    assert 'name="returned_on"' not in words(answer)
    # The next transfer has a page of its own facts, and the first one's page cannot take it back.
    execute(order, [refund], operator, bank_ref="TR-2")
    assert "TR-2" in words(client.get(url(refund)))
    assert "صفحه را دوباره باز کنید" in words(client.post(url(refund), data))
    assert Refund.objects.get().bank_ref == "TR-2"


def test_only_the_owner_finds_it_and_may_open_it(buyer, plan, operator, client):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator, bank_ref="TR-1")
    helper = User.objects.create_user("helper@example.test", is_staff=True)
    helper.user_permissions.set(Permission.objects.all())
    staff = signed_in(helper)
    assert url(refund) not in staff.get(page(order)).content.decode()
    for method in (staff.get, staff.post):
        assert method(url(refund), facts(refund)).status_code == 403
    assert client.post(url(refund), facts(refund)).status_code == 302  # to the sign-in
    assert not ReturnedTransfer.objects.exists()
    back(refund, operator)
    assert "برگشته از بانک" in staff.get(page(order)).content.decode()
    helper.user_permissions.remove(Permission.objects.get(codename="view_refund"))
    assert "برگشته از بانک" not in signed_in(helper).get(page(order)).content.decode()


def test_a_refund_never_sent_or_of_another_order_is_not_found(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    other, [sent] = owe(buyer, plan, operator)
    execute(other, [sent], operator)
    owner = signed_in(operator)
    assert owner.get(url(refund)).status_code == 404
    address = reverse("admin:orders_order_return_transfer", args=[order.pk, sent.pk])
    assert owner.post(address, facts(sent)).status_code == 404
    assert Refund.objects.filter(status="executed").count() == 1


def test_the_page_names_the_other_order_its_reference_is_on(buyer, plan, operator):
    pairs = [owe(buyer, plan, operator) for _ in range(2)]
    for order, refunds in pairs:
        execute(order, refunds, operator, bank_ref="TR-1")
    [(_, [refund]), (other, _)] = pairs
    body = signed_in(operator).get(url(refund)).content.decode()
    assert "برگشتش را در همان سفارش هم ثبت کنید" in body
    assert f"سفارش {to_panel_digits(other.order_number)} هم ثبت شده" in body


def test_the_reference_of_the_transfer_that_came_back_is_asked_about_once(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator, bank_ref="TR-1")
    back(refund, operator)
    client = signed_in(operator)
    record = reverse("admin:orders_order_execute_refunds", args=[order.pk])
    data = {**post_data([refund]), "bank_ref": "TR-۱"}
    answer = client.post(record, data)
    assert answer.status_code == 400 and "برگردانده است" in words(answer)
    told = re.findall(r'name="told" value="([^"]+)"', words(answer))
    assert client.post(record, {**data, "told": told}).status_code == 302
    assert Refund.objects.get().status == "executed"


def test_the_daily_check_and_the_report_show_the_return(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator, bank_ref="TR-1")
    client = signed_in(operator)
    daily = reverse("admin:orders_order_reconciliation")
    report = reverse("admin:orders_order_report")
    assert "برگشته از بانک" not in words(client.get(daily)) + words(client.get(report))
    back(refund, operator)
    body = words(client.get(daily))
    assert "بازپرداخت‌های برگشته از بانک" in body and "بانک در این روز برگرداند" in body
    assert "TR-1" in body and "در این روز واریز شد" in body
    assert "بازپرداخت برگشته از بانک، ۱ مورد" in words(client.get(report))


def test_a_second_transfer_dated_before_the_first_came_back_is_asked_about(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    start = timezone.now()
    with time_machine.travel(start + timedelta(days=1), tick=False):
        execute(order, [refund], operator, bank_ref="TR-1")
    with time_machine.travel(start + timedelta(days=5), tick=False):
        back(refund, operator)
        client = signed_in(operator)
        record = reverse("admin:orders_order_execute_refunds", args=[order.pk])
        early = format_jalali(start + timedelta(days=2), with_month_name=False)
        data = {**post_data([refund]), "bank_date": early}
        answer = client.post(record, data)
        assert answer.status_code == 400 and "پیش از برگشت واریز قبلی" in words(answer)
        assert Refund.objects.get().status == "owed"
        told = re.findall(r'name="told" value="([^"]+)"', words(answer))
        assert client.post(record, {**data, "told": told}).status_code == 302
        # Sent again on the very day it came back: nothing is odd about that.
        back(refund, operator)
        today = {**post_data([refund]), "bank_ref": "TR-3"}
        assert client.post(record, today).status_code == 302
