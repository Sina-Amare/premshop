"""The order list: every order, and its groups by the state each order leads with."""

import re

import pytest
from django.urls import reverse

from apps.accounts.models import User
from apps.core.formatting import to_persian_digits
from apps.orders import views
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_order_detail import order_for_state

pytestmark = pytest.mark.django_db(transaction=True)


def listed(client, query=""):
    body = client.get(reverse("order-list") + query).content.decode()
    nav = re.search(r'<nav class="order-tabs".*?</nav>', body, re.S)
    numbers = re.findall(r"<small>سفارش (.+?)، ", body)
    return body, nav.group(0) if nav else "", numbers


def tabs(nav):
    return [
        (re.sub(r"<[^>]+>|\s+", " ", label).strip(), "aria-current" in attrs)
        for attrs, label in re.findall(r"<a([^>]*)>(.*?)</a>", nav, re.S)
    ]


def numbers_of(*orders):
    return {to_persian_digits(order.order_number) for order in orders}


def test_each_order_sits_under_the_state_it_leads_with_and_the_open_ones_stand_first(
    client, buyer, plan, operator
):
    # An open unpaid order refuses a second one, so it is placed last.
    built = {
        state: order_for_state(buyer, plan, operator, state)
        for state in ("expired", "refunded", "delivered", "queued", "mixed_refund", "unpaid")
    }
    client.force_login(buyer)
    _, nav, every = listed(client)
    assert tabs(nav) == [
        ("همه ۶", True),
        ("در انتظار پرداخت ۱", False),
        ("در جریان ۲", False),
        ("تحویل‌شده ۱", False),
        ("لغوشده ۲", False),
    ]
    # What waits for the customer first, then what is on its way, then the rest by date.
    first = ("unpaid", "mixed_refund", "queued", "delivered", "refunded", "expired")
    assert every == [to_persian_digits(built[state].order_number) for state in first]
    _, _, unpaid = listed(client, "?tab=unpaid")
    assert set(unpaid) == numbers_of(built["unpaid"])
    _, nav, current = listed(client, "?tab=current")
    assert tabs(nav)[2] == ("در جریان ۲", True)
    # A delivered product beside a refund still owed keeps the order in progress.
    assert set(current) == numbers_of(built["queued"], built["mixed_refund"])
    _, _, delivered = listed(client, "?tab=delivered")
    assert set(delivered) == numbers_of(built["delivered"])
    _, _, closed = listed(client, "?tab=cancelled")
    assert set(closed) == numbers_of(built["refunded"], built["expired"])


def test_orders_of_one_kind_need_no_groups_and_an_empty_one_leads_back(
    client, buyer, plan, operator
):
    order = order_for_state(buyer, plan, operator, "delivered")
    client.force_login(buyer)
    _, nav, numbers = listed(client)
    assert nav == "" and set(numbers) == numbers_of(order)
    # A saved address of a group that has emptied since.
    body, nav, numbers = listed(client, "?tab=current")
    assert numbers == [] and "سفارشی در جریان ندارید." in body
    assert tabs(nav) == [("همه ۱", False), ("در جریان ۰", True), ("تحویل‌شده ۱", False)]
    _, nav, numbers = listed(client, "?tab=../everything")
    assert nav == "" and set(numbers) == numbers_of(order)


def test_a_customer_without_orders_sees_no_groups(client, buyer):
    client.force_login(buyer)
    body, nav, numbers = listed(client)
    assert nav == "" and numbers == []
    assert "<h2>هنوز سفارشی ثبت نکرده‌اید</h2>" in body


def test_the_counts_hold_only_the_customers_own_orders(client, buyer, plan, operator):
    order_for_state(buyer, plan, operator, "queued")
    other = User.objects.create_user("other@example.test")
    hidden = order_for_state(other, plan, operator, "delivered")
    client.force_login(buyer)
    body, nav, _ = listed(client, "?tab=delivered")
    assert tabs(nav) == [("همه ۱", False), ("در جریان ۱", False), ("تحویل‌شده ۰", True)]
    assert to_persian_digits(hidden.order_number) not in body


def test_a_page_of_a_group_links_to_its_next_page_in_the_same_group(
    client, buyer, plan, operator, monkeypatch
):
    monkeypatch.setattr(views, "ORDERS_PER_PAGE", 1)
    for _ in range(2):
        order_for_state(buyer, plan, operator, "delivered")
    client.force_login(buyer)
    body, _, numbers = listed(client, "?tab=delivered")
    assert len(numbers) == 1
    assert 'href="?tab=delivered&amp;page=2"' in body
