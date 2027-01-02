"""The sections of the customer's order page: which one opens first, what the requests and the
delivery say there, and a renewal's name from the order to the checkout."""

import re
from datetime import timedelta

import pytest
import time_machine
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Plan, Product
from apps.core.formatting import to_persian_digits
from apps.notifications.models import Notification
from apps.orders import services
from apps.orders.models import OrderItemEvent
from apps.orders.selectors import customer_orders
from apps.orders.tests.test_customer_delivery import delivered, request_code, verified
from apps.orders.tests.test_delivery import deliver
from apps.orders.tests.test_input_clock import act, purchase
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_order_detail import (
    card_of,
    order_for_state,
    page,
    said_of,
    second_plan,
    section_of,
    text,
)
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.orders.tests.test_replacement import ANSWER, reject, replace
from apps.orders.tests.test_request_answers import WORDS, ask

pytestmark = pytest.mark.django_db(transaction=True)
SECTIONS = ("delivery", "requests", "purchase", "tracking")


def opened(body):
    return re.findall(r'<section class="order-panel" id="order-(\w+)"[^>]* data-open>', body)


@pytest.mark.parametrize(
    "state, first",
    [
        ("unpaid", "purchase"),
        ("queued", "purchase"),
        ("waiting", "purchase"),
        ("owed", "purchase"),
        ("mixed_refund", "delivery"),
        ("delivered", "delivery"),
        ("claimed", "requests"),
        ("rejected", "requests"),
    ],
)
def test_the_page_opens_on_the_section_its_state_is_about(
    client, buyer, plan, operator, state, first
):
    body = page(client, buyer, order_for_state(buyer, plan, operator, state))
    assert opened(body) == [first]
    # Each section is printed once and named in the links above it, in one order.
    linked = re.findall(r'<a href="#order-(\w+)"', body.split('class="order-nav"', 1)[1])
    shown = [name for name in SECTIONS if f'id="order-{name}"' in body]
    assert linked[: len(shown)] == shown and {"purchase", "tracking"} <= set(shown)


def test_a_rejection_leads_the_page_for_a_week_and_its_answer_stays_after(
    client, buyer, plan, operator
):
    with time_machine.travel(timezone.now() - timedelta(days=8), tick=False) as clock:
        order, item = delivered(buyer, plan, operator)
        ask(item, buyer)
        reject(item, operator, note="یادداشت خصوصی کارکنان")
        clock.shift(timedelta(days=6, hours=23))
        body = page(client, buyer, order)
        assert "را رد کردیم" in said_of(body) and opened(body) == ["requests"]
        clock.shift(timedelta(hours=2))
        body = page(client, buyer, order)
        assert "را رد کردیم" not in card_of(body) and opened(body) == ["delivery"]
    assert ANSWER in section_of(body, "order-requests")
    assert "یادداشت خصوصی" not in body


def test_requests_are_numbered_newest_first_each_with_its_own_outcome(
    client, buyer, plan, operator
):
    order, item = delivered(buyer, plan, operator)
    ask(item, buyer, reason="details_failed")
    replace(item, operator)
    ask(item, buyer)
    reject(item, operator)
    ask(item, buyer, detail="باز هم وارد نمی‌شود.")
    requests = section_of(page(client, buyer, order), "order-requests")
    rows = re.findall(r'<details class="order-request"(.*?)</details>', requests, re.S)
    assert [re.search(r'data-state="(\w+)"', row)[1] for row in rows] == [
        "open",
        "rejected",
        "replaced",
    ]
    assert [to_persian_digits(n) in text(row) for n, row in zip((3, 2, 1), rows, strict=True)] == [
        True
    ] * 3
    assert " open>" in rows[0] and " open>" not in rows[1]
    assert ANSWER in rows[1] and ANSWER not in rows[0] + rows[2]
    # What the customer wrote is the operator's to read; the page only says it arrived.
    assert WORDS not in requests and "توضیحتان را هم دریافت کردیم." in rows[0]


def test_a_rejection_from_before_answers_points_to_support(client, buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    ask(item, buyer)
    reject(item, operator)
    services.ClaimDetail.objects.update(answer=None)
    assert OrderItemEvent.objects.latest("pk").note
    requests = section_of(page(client, buyer, order), "order-requests")
    assert "data-claim-answer" not in requests and "برای پرسیدن دلیل" in requests


def test_the_ten_minutes_end_when_they_end_however_often_the_page_is_read(
    client, buyer, plan, operator
):
    order, _ = delivered(buyer, plan, operator)
    with time_machine.travel(timezone.now(), tick=False) as clock:
        client.force_login(buyer)
        verified(order, buyer, client.session.session_key)
        until = timezone.localtime(timezone.now() + timedelta(minutes=10)).strftime("%H:%M")
        for _ in range(3):
            body = client.get(reverse("order-detail", args=[order.order_number])).content.decode()
            assert f"تا ساعت {to_persian_digits(until)}" in text(section_of(body, "order-delivery"))
            clock.shift(timedelta(minutes=3))
        clock.shift(timedelta(minutes=2))
        body = client.get(reverse("order-detail", args=[order.order_number])).content.decode()
        assert "تا ساعت" not in text(section_of(body, "order-delivery"))


def test_what_was_wrong_is_read_above_the_box_that_asks_again(client, buyer, plan, operator):
    order, item = purchase(buyer, plan, operator, telegram=False, kind="email")
    act(services.request_input, item, operator, question="این جیمیل عضو گروه خانوادگی دیگری است.")
    card = card_of(page(client, buyer, order))
    assert card.index("این جیمیل عضو گروه") < card.index("<form")


def test_a_renewal_says_which_order_it_renews_and_which_email_to_write(
    client, buyer, plan, operator
):
    Product.objects.filter(pk=plan.product_id).update(renewable=True)
    order, item = delivered(buyer, plan, operator)
    # Since then the plan asks for the email it is activated on.
    Plan.objects.filter(pk=plan.pk).update(input_type="email", requires_customer_input=True)
    client.force_login(buyer)
    client.post(reverse("cart-renew", args=[item.pk]))
    named = f"تمدید سفارش {to_persian_digits(order.order_number)}"
    assert named in client.get(reverse("cart")).content.decode()
    checkout = client.get(reverse("checkout")).content.decode()
    assert named in checkout and "برای تمدید، همان ایمیلی را بنویسید" in checkout
    # A first purchase of the same plan is told neither.
    client.post(reverse("cart-add"), {"plan": plan.pk})
    buyer.cart.items.update(renews=None)
    checkout = client.get(reverse("checkout")).content.decode()
    assert "تمدید سفارش" not in checkout and "برای تمدید" not in checkout


def two_products(buyer, plan, operator):
    """One order of two products, both delivered."""
    second = second_plan()
    order, items = paid_order(
        buyer, operator, [services.OrderLine(plan, 1), services.OrderLine(second, 1)]
    )
    for item in items:
        deliver(item, operator)
    return order, *items


def test_an_answer_names_only_the_product_it_was_given_for(client, buyer, plan, operator):
    order, first, other = two_products(buyer, plan, operator)
    ask(first, buyer)
    reject(first, operator)
    named, unnamed = (one.product_snapshot["name"] for one in (first, other))
    heading = re.search(r'id="order-next-title">(.*?)</h2>', page(client, buyer, order), re.S)[1]
    assert "را رد کردیم" in heading and named in heading and unnamed not in heading
    ask(first, buyer, detail="باز هم کار نمی‌کند.")
    replace(first, operator)
    heading = re.search(r'id="order-next-title">(.*?)</h2>', page(client, buyer, order), re.S)[1]
    assert "انجام شد" in heading and named in heading and unnamed not in heading


def test_a_refund_of_the_days_left_says_why_it_is_less_than_the_price(
    client, buyer, plan, operator, django_assert_num_queries
):
    with time_machine.travel(timezone.now() - timedelta(days=3), tick=False) as clock:
        order, item = delivered(buyer, plan, operator)
        clock.shift(timedelta(days=3))
        ask(item, buyer, reason="stopped_early")
        cancel(item, operator, reason="warranty_refund")
    item.refresh_from_db()
    assert 0 < item.refund.amount < item.paid_amount
    assert "مبلغ روزهای باقی‌مانده‌ی گارانتی" in card_of(page(client, buyer, order))
    # What was paid is read for every such refund, so it comes with the orders themselves.
    found = list(customer_orders(buyer))
    with django_assert_num_queries(0):
        assert [row.paid_amount for one in found for row in one.items.all()] == [item.paid_amount]
    share = "سهم روزهای باقی‌مانده‌ی گارانتی"
    mail = Notification.objects.filter(template_name="item_cancelled").latest("pk")
    assert share in mail.text_body and share in mail.html_body


def test_a_full_refund_says_nothing_of_days(client, buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    ask(item, buyer, reason="details_failed")
    cancel(item, operator, reason="warranty_refund")
    assert item.paid_amount == item.__class__.objects.get(pk=item.pk).refund.amount
    assert "روزهای باقی‌مانده" not in page(client, buyer, order)
    assert "سهم روزهای" not in Notification.objects.latest("pk").text_body


def test_a_code_asked_for_in_another_browser_is_not_asked_for_here(client, buyer, plan, operator):
    order, _ = delivered(buyer, plan, operator)
    request_code(order, buyer, "another-browser")
    client.force_login(buyer)
    refused = client.post(reverse("order-delivery-code", args=[order.order_number]))
    body = refused.content.decode()
    assert refused.status_code == 400
    assert "یک دقیقه دیگر می‌توانید کد جدید بگیرید" in body and 'name="code"' not in body
