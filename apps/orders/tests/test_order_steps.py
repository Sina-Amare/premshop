"""The order list and the order page name one state, one clock and one next step, and an
operator who handles an order can go on to the next or back to the list they came from."""

import re
from datetime import timedelta
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone, translation

from apps.accounts.models import User
from apps.orders import panel_steps
from apps.orders.models import OrderItem
from apps.orders.services import cancel_unpaid_order
from apps.orders.tests.test_delivery import deliver, queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel
from apps.orders.tests.test_queue_admin import listing, make_order
from apps.orders.tests.test_replacement import claim

pytestmark = pytest.mark.django_db


def order_page(order):
    return reverse("admin:orders_order_change", args=[order.pk])


def first_section(client, order):
    body = client.get(order_page(order)).content.decode()
    return body.split('<section class="order-now"', 1)[1].split("</section>", 1)[0]


def staff_with(client, *codenames):
    user = User.objects.create_user("steps-staff@example.test", is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    client.force_login(user)
    return user


@pytest.mark.parametrize(
    "seconds, words",
    [
        (0, "کمتر از یک دقیقه"),
        (59, "کمتر از یک دقیقه"),
        (60, "۱ دقیقه"),
        (3600, "۱ ساعت"),
        (3660, "۱ ساعت و ۱ دقیقه"),
        (86400, "۱ روز"),
        (90000, "۱ روز و ۱ ساعت"),
    ],
)
def test_a_length_of_time_is_said_in_words(seconds, words):
    with translation.override("fa"):
        assert panel_steps.duration(seconds) == words


def test_a_deadline_is_coloured_only_when_it_is_near(client, operator, buyer, plan):
    client.force_login(operator)
    now = timezone.now()
    make_order(buyer, plan, due_at=now + timedelta(hours=30))
    make_order(buyer, plan, due_at=now + timedelta(hours=5))
    make_order(buyer, plan, due_at=now - timedelta(hours=1))
    body = client.get(listing()).content.decode()
    assert re.findall(r'class="order-queue-time" data-clock="(\w+)"', body) == [
        "overdue",
        "soon",
        "remaining",
    ]


def test_every_state_opens_with_what_to_do_and_its_control(client, operator, buyer, plan):
    client.force_login(operator)
    now = timezone.now()
    waiting = make_order(buyer, plan, "AWAITING_INPUT", input_requested_at=now)
    text = first_section(client, waiting)
    assert "گرفتن اطلاعات فعال‌سازی از مشتری" in text
    assert ">ثبت دریافت اطلاعات</button>" in text

    order, item = queued(buyer, plan, operator)
    text = first_section(client, order)
    assert "تحویل \u2068" in text and "مهلت:" in text
    assert text.count("order-input-primary") == 1 and ">تحویل</a>" in text

    deliver(item, operator)
    text = first_section(client, order)
    assert "این سفارش تحویل داده شده است" in text and "کاری نمانده است." in text

    item.refresh_from_db()
    claim(item, operator)
    text = first_section(client, order)
    assert "رسیدگی به درخواست تعویض" in text and ">تعویض یا رد درخواست</a>" in text

    owed, owed_item = queued(buyer, plan, operator)
    cancel(owed_item, operator)
    text = first_section(client, owed)
    assert "واریز بازپرداخت" in text and ">ثبت واریز بازپرداخت</a>" in text

    cancelled = make_order(buyer, plan, "PENDING_PAYMENT")
    cancel_unpaid_order(order_id=cancelled.pk, actor=operator, note="لغو آزمایشی")
    text = first_section(client, cancelled)
    assert "این سفارش لغو شده است" in text and "پولی به مشتری بدهکار نیستید" in text

    # Last: a buyer with an unpaid order places no other.
    unpaid = make_order(buyer, plan, "PENDING_PAYMENT")
    text = first_section(client, unpaid)
    assert "منتظر پرداخت مشتری" in text and "خودکار لغو می‌شود" in text


def test_an_account_that_may_only_look_is_told_why_there_is_no_control(client, buyer, plan):
    order = make_order(buyer, plan, due_at=timezone.now() + timedelta(hours=2))
    staff_with(client, "view_order")
    text = first_section(client, order)
    assert "حساب شما اجازه‌ی این کار را ندارد." in text
    assert "order-input-primary" not in text
    row = client.get(listing()).content.decode()
    assert "order-row-view" in row and "order-row-action" not in row


def test_a_row_carries_the_filtered_list_through_the_work_and_back(client, operator, buyer, plan):
    """List, order, delivery, order: the way back is the same tab, search and page."""
    client.force_login(operator)
    order, item = queued(buyer, plan, operator)
    came_from = f"{listing()}?tab=queued&q={quote(buyer.email)}"
    body = client.get(came_from).content.decode()
    row = re.search(r'class="order-input-action order-row-action" href="([^"]+)"', body).group(1)
    link = urlsplit(row.replace("&amp;", "&"))
    assert link.path == reverse("admin:orders_order_deliver", args=[order.pk, item.pk])
    assert unquote(parse_qs(link.query)["return_to"][0]) == unquote(came_from)

    page = client.get(order_page(order), {"return_to": came_from})
    assert page.context["list_url"] == came_from
    assert "بازگشت به فهرست سفارش‌ها" in page.content.decode()
    work = client.get(
        reverse("admin:orders_order_deliver", args=[order.pk, item.pk]), {"return_to": came_from}
    )
    back = urlsplit(work.context["order_href"])
    assert back.path == order_page(order)
    assert parse_qs(back.query)["return_to"] == [came_from]


@pytest.mark.parametrize("address", ["https://evil.example/", "//evil.example/", "/shop/"])
def test_a_way_back_never_leaves_the_panel(client, operator, buyer, plan, address):
    client.force_login(operator)
    order = make_order(buyer, plan)
    page = client.get(order_page(order), {"return_to": address})
    assert page.context["list_url"].startswith(listing())
    assert address not in page.content.decode()


def test_a_handled_order_offers_the_next_one_in_the_same_queue(client, operator, buyer, plan):
    client.force_login(operator)
    now = timezone.now()
    handled, item = queued(buyer, plan, operator)
    deliver(item, operator)
    urgent = make_order(buyer, plan, due_at=now + timedelta(hours=1))
    make_order(buyer, plan, due_at=now + timedelta(hours=9))
    page = client.get(order_page(handled), {"return_to": f"{listing()}?tab=queued"})
    following = page.context["next_order"]
    assert urlsplit(following["url"]).path == order_page(urgent)
    assert following["rest"] == 2
    # The page of a finished order has one button, and it is the next order's.
    now_part = page.content.decode().split('<section class="order-now"', 1)[1]
    now_part = now_part.split("</section>", 1)[0]
    assert now_part.count("order-input-primary") == 1
    assert following["url"].replace("&", "&amp;") in now_part


def test_the_state_of_a_single_product_is_written_once(client, operator, buyer, plan):
    client.force_login(operator)
    order = make_order(buyer, plan, due_at=timezone.now() + timedelta(hours=3))
    body = client.get(order_page(order)).content.decode()
    above_history = body.split('id="order-history-title"', 1)[0]
    assert above_history.count('class="order-status"') == 1
    item = order.items.get()
    item.pk = None
    item.status, item.delivered_at = OrderItem.Status.DELIVERED, timezone.now()
    item.save()
    body = client.get(order_page(order)).content.decode()
    products = body.split('id="order-products-title"', 1)[1].split('id="order-money-title"', 1)[0]
    # With two, each names its own.
    assert products.count('class="order-status"') == 2


def test_an_empty_tab_says_why_and_where_the_other_orders_are(client, operator, buyer, plan):
    client.force_login(operator)
    make_order(buyer, plan, "AWAITING_INPUT", input_requested_at=timezone.now())
    body = client.get(listing(), {"tab": "queued"}).content.decode()
    empty = body.split('<section class="order-queue-empty">', 1)[1].split("</section>", 1)[0]
    assert "سفارشی در صف تحویل نیست." in empty
    assert 'href="?tab=waiting"' in empty and "منتظر اطلاعات مشتری (۱)" in empty
