"""The order list and the order page name one state, one clock and one next step, and an
operator who handles an order can go on to the next or back to the list they came from."""

import re
from datetime import timedelta
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone, translation

from apps.accounts.models import User
from apps.orders import panel_steps
from apps.orders.models import Order, OrderItem, UnpaidExpirySweep
from apps.orders.services import (
    OrderLine,
    cancel_unpaid_order,
    expire_unpaid_orders,
    request_input,
    resume_input,
)
from apps.orders.tests.test_delivery import deliver, queued
from apps.orders.tests.test_input_clock import act, purchase
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.orders.tests.test_queue_admin import listing, make_order
from apps.orders.tests.test_replacement import CLAIM, claim

pytestmark = pytest.mark.django_db


def order_page(order):
    return reverse("admin:orders_order_change", args=[order.pk])


def first_section(client, order):
    """The head of the page: what waits, and for whom."""
    body = client.get(order_page(order)).content.decode()
    return body.split('<section class="order-now"', 1)[1].split("</section>", 1)[0]


def open_work(client, order, item=None, **query):
    """The work that stands open on the page, with what it needs beside it."""
    page = client.get(order_page(order), {**({"item": item.pk} if item else {}), **query})
    return page.content.decode().split('<div class="order-desk">', 1)[1].split("order-tabs", 1)[0]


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
    assert "گرفتن اطلاعات فعال‌سازی" in text and "از مشتری" in text
    assert ">ثبت دریافت اطلاعات</button>" in open_work(client, waiting)

    order, item = queued(buyer, plan, operator)
    text = first_section(client, order)
    assert "تحویل \u2068" in text and "مهلت تحویل:" in text
    # The form itself stands open, so nothing has to be opened first.
    work = open_work(client, order)
    assert "order-input-primary" not in text and work.count("order-input-primary") == 1
    assert re.search(r'value="preview"[^>]*>پیش‌نمایش</button>', work)

    deliver(item, operator)
    text = first_section(client, order)
    assert "این سفارش تحویل داده شده است" in text and "کاری نمانده است." in text

    item.refresh_from_db()
    claim(item, operator)
    text = first_section(client, order)
    assert "درخواست تعویض \u2068" in text
    # Why the customer asked stands beside the answers, and no answer is chosen for the operator.
    work = open_work(client, order)
    assert CLAIM in work
    assert re.findall(r'id="answer-(\w+)"', work) == ["new", "reject", "cancel"]
    assert not re.search(r'id="answer-\w+"[^>]* checked', work)

    owed, owed_item = queued(buyer, plan, operator)
    cancel(owed_item, operator)
    text = first_section(client, owed)
    assert "واریز بازپرداخت" in text and "در انتظار واریز" in text
    assert ">ثبت واریز بازپرداخت</button>" in open_work(client, owed)

    cancelled = make_order(buyer, plan, "PENDING_PAYMENT")
    cancel_unpaid_order(order_id=cancelled.pk, actor=operator, note="لغو آزمایشی")
    text = first_section(client, cancelled)
    assert "این سفارش لغو شده است" in text and "پولی به مشتری بدهکار نیستید" in text

    # Last: a buyer with an unpaid order places no other.
    unpaid = make_order(buyer, plan, "PENDING_PAYMENT")
    text = first_section(client, unpaid)
    assert "در انتظار پرداخت مشتری" in text and "خودکار لغو می‌شود" in text
    assert ">ثبت پرداخت</button>" in open_work(client, unpaid)


def test_an_order_nothing_cancels_does_not_promise_it(client, operator, buyer, plan):
    """The list said that the program was off, and the order's own page that it would be cancelled
    in a few minutes."""
    client.force_login(operator)
    now = timezone.now()
    order = make_order(buyer, plan, "PENDING_PAYMENT")
    Order.objects.filter(pk=order.pk).update(unpaid_expires_at=now - timedelta(hours=2))
    promise = "سفارش تا چند دقیقه‌ی دیگر خودکار لغو می‌شود."
    start = f"{reverse('admin:notifications_messaging_status')}#background"

    UnpaidExpirySweep.objects.create(last_success_at=now, processed_count=0, overdue_count=0)
    text = first_section(client, order)
    assert promise in text and "order-input-primary" not in text
    assert text.count(">ثبت پرداخت</a>") == 1  # the payment, if it came

    # The program runs, and the check itself fails.
    UnpaidExpirySweep.objects.update(last_success_at=now - timedelta(hours=1))
    text = first_section(client, order)
    assert "لغو خودکار سفارش‌های پرداخت‌نشده خطا داده است" in text
    assert promise not in text and start not in text

    cache.clear()
    text = first_section(client, order)
    assert "لغو خودکار سفارش‌ها فعلاً انجام نمی‌شود، برای همین این سفارش لغو نشده" in text
    assert promise not in text


def test_money_that_comes_after_the_deadline_still_has_its_place(client, operator, buyer, plan):
    """An order was cancelled at 24 hours, and the money that arrived for it could not be
    recorded anywhere."""
    client.force_login(operator)
    order = make_order(buyer, plan, "PENDING_PAYMENT")
    Order.objects.filter(pk=order.pk).update(unpaid_expires_at=timezone.now())
    pay = reverse("admin:orders_order_record_manual_payment", args=[order.pk])
    received = "اگر پولش به حساب رسیده است، پرداخت را ثبت کنید"
    text = first_section(client, order)
    assert "مهلت پرداخت این سفارش تمام شده است" in text and f"{received}." in text
    assert f'href="{pay}' in text

    assert expire_unpaid_orders() == 1
    text = first_section(client, order)
    assert "این سفارش لغو شده است" in text and f'href="{pay}' in text
    assert f"{received} تا سفارش دوباره باز شود." in text
    assert "order-input-primary" not in text  # nothing waits here unless the money has come

    staff_with(client, "view_order", "change_order", "change_orderitem")
    text = first_section(client, order)
    assert "پولی به مشتری بدهکار نیستید" in text and pay not in text and received not in text


STOPPED = "کارهای خودکار فروشگاه انجام نمی‌شود."


def test_a_page_that_promises_the_programs_work_says_that_it_is_off(client, operator, buyer, plan):
    """The delivery page promised a message to the customer, with nothing there to send it."""
    client.force_login(operator)
    order, item = queued(buyer, plan, operator)
    owed, owed_item = queued(buyer, plan, operator)
    cancel(owed_item, operator)
    unpaid = make_order(buyer, plan, "PENDING_PAYMENT")
    pages = [
        order_page(order),
        reverse("admin:orders_order_deliver", args=[order.pk, item.pk]),
        reverse("admin:orders_order_item_action", args=[order.pk, item.pk, "cancel"]),
        reverse("admin:orders_order_execute_refunds", args=[owed.pk]),
        reverse("admin:orders_order_record_manual_payment", args=[unpaid.pk]),
        reverse("admin:notifications_notification_changelist"),
        reverse("admin:core_mailattempt_changelist"),
    ]

    def body(page):
        # A refused cancellation draws the delivery page again, at an address of its own.
        response = client.post(page) if "/action/" in page else client.get(page)
        assert response.status_code in (200, 400), page
        return response.content.decode()

    for page in pages:
        assert STOPPED not in body(page), page
    cache.clear()
    start = f"{reverse('admin:notifications_messaging_status')}#background"
    for page in pages:
        assert body(page).count(STOPPED) == 1 and f'href="{start}"' in body(page), page
    assert STOPPED not in body(reverse("admin:catalog_product_changelist"))

    # Whoever may not open the page where it is started is told whom to ask.
    staff_with(client, "view_order")
    page = body(order_page(order))
    assert STOPPED in page and "به مدیر فروشگاه خبر بدهید." in page and start not in page


def test_an_account_that_may_only_look_is_told_why_there_is_no_control(client, buyer, plan):
    order = make_order(buyer, plan, due_at=timezone.now() + timedelta(hours=2))
    staff_with(client, "view_order")
    text = first_section(client, order)
    assert "حساب شما اجازه‌ی این کار را ندارد." in text
    assert "order-input-primary" not in text
    row = client.get(listing()).content.decode()
    assert "order-row-view" in row and "order-row-action" not in row


def test_a_row_carries_the_filtered_list_through_the_work_and_back(client, operator, buyer, plan):
    """List, the work open in its order, and back: the same tab, search and page. The address the
    delivery had of its own opens the same work and keeps the way back."""
    client.force_login(operator)
    order, item = queued(buyer, plan, operator)
    came_from = f"{listing()}?tab=queued&q={quote(buyer.email)}"
    body = client.get(came_from).content.decode()
    row = re.search(r'class="order-input-action order-row-action" href="([^"]+)"', body).group(1)
    link = urlsplit(row.replace("&amp;", "&"))
    assert link.path == order_page(order) and parse_qs(link.query)["item"] == [str(item.pk)]
    assert unquote(parse_qs(link.query)["return_to"][0]) == unquote(came_from)

    page = client.get(order_page(order), {"return_to": came_from})
    assert page.context["list_url"] == came_from
    assert "بازگشت به فهرست سفارش‌ها" in page.content.decode()
    work = client.get(
        reverse("admin:orders_order_deliver", args=[order.pk, item.pk]), {"return_to": came_from}
    )
    assert work.context["list_url"] == came_from and work.context["work"]["item"] == item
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
    assert "<h2>سفارشی در صف تحویل نیست</h2>" in empty
    assert 'href="?tab=waiting"' in empty and ">اطلاعات (۱)</a>" in empty


def cancelled_beside(buyer, plan, operator):
    """A paid order of two products: the first still to deliver, the second owed back."""
    plan.telegram_required, plan.input_type, plan.max_quantity = False, "none", 2
    plan.save()
    order, items = paid_order(buyer, operator, [OrderLine(plan, 2)])
    cancel(items[1], operator)
    return order, items


@pytest.mark.parametrize("other", ["queued", "claimed"])
def test_an_owed_refund_can_be_recorded_while_another_product_comes_first(
    client, operator, buyer, plan, other
):
    client.force_login(operator)
    order, items = cancelled_beside(buyer, plan, operator)
    if other == "claimed":
        deliver(items[0], operator)
        claim(items[0], operator)
    refund = reverse("admin:orders_order_execute_refunds", args=[order.pk])
    # The page is about the delivery, and never holds two forms of two works; the refund is named
    # above it and one press away.
    assert refund not in client.get(order_page(order)).content.decode()
    waiting = re.findall(
        r'<a href="([^"]+)">\s*واریز بازپرداخت', first_section(client, order).split("<h2", 1)[0]
    )
    assert waiting == [f"{order_page(order)}?item={items[1].pk}"]
    assert f'action="{refund}"' in client.get(waiting[0]).content.decode()


def test_an_owed_refund_that_comes_first_has_one_control(client, operator, buyer, plan):
    client.force_login(operator)
    order, items = cancelled_beside(buyer, plan, operator)
    deliver(items[0], operator)
    refund = reverse("admin:orders_order_execute_refunds", args=[order.pk])
    assert open_work(client, order).count(f'action="{refund}"') == 1
    assert client.get(order_page(order)).content.decode().count(refund) == 1


def test_a_tab_of_one_errand_offers_that_errand(client, operator, buyer, plan):
    client.force_login(operator)
    order, items = cancelled_beside(buyer, plan, operator)

    def button(tab):
        body = client.get(listing(), {"tab": tab}).content.decode()
        found = re.search(r'order-row-action" href="([^"]+)">([^<]+)<', body)
        assert found is not None
        address = urlsplit(found[1].replace("&amp;", "&"))
        assert address.path == order_page(order)
        return parse_qs(address.query)["item"][0], found[2]

    assert button("refunds") == (str(items[1].pk), "ثبت واریز")
    # Everywhere else the order's own first step stands.
    assert button("queued") == button("all") == (str(items[0].pk), "تحویل")


def test_the_next_order_does_not_lead_back_to_another_customer(client, operator, buyer, plan):
    client.force_login(operator)
    now = timezone.now()
    opened = make_order(buyer, plan, due_at=now + timedelta(hours=1))
    make_order(buyer, plan, due_at=now + timedelta(hours=9))

    def way_back(came_from):
        page = client.get(order_page(opened), {"return_to": came_from})
        return parse_qs(urlsplit(page.context["next_order"]["url"]).query)["return_to"]

    queue = f"{listing()}?tab=queued"
    customer = reverse("admin:accounts_user_change", args=[buyer.pk])
    assert way_back(customer) == way_back(f"{listing()}?q=1007") == [queue]
    # A queue being worked through keeps its own page and order.
    assert way_back(f"{queue}&p=1") == [f"{queue}&p=1"]


def test_the_waiting_step_names_the_way_the_customer_can_answer(client, operator, buyer, plan):
    client.force_login(operator)
    order, item = purchase(buyer, plan, operator, telegram=False, kind="email")
    act(request_input, item, operator)
    text = first_section(client, order)
    assert "مشتری می‌تواند اطلاعات را در صفحه‌ی سفارشش بنویسد" in text
    # The customer has no such form when the plan is activated over Telegram.
    order, _ = purchase(buyer, plan, operator, telegram=True, kind="email")
    text = first_section(client, order)
    assert "در صفحه‌ی سفارشش بنویسد" not in text and "تلگرام" in text


def test_details_that_arrived_after_a_request_are_not_called_unneeded(
    client, operator, buyer, plan
):
    """The operator asked for them on a product that needs none by itself; once they came, the page
    said again that none are needed."""
    client.force_login(operator)
    order, item = queued(buyer, plan, operator)

    assert 'id="order-input"' not in open_work(client, order)
    act(request_input, item, operator)
    assert "از مشتری خواسته‌اید اطلاعاتش را بفرستد." in open_work(client, order)
    act(resume_input, item, operator)
    text = open_work(client, order).split('id="order-input"', 1)[1].split("</section>", 1)[0]
    assert "رسیده" in text and "مشتری هنگام خرید یا در تلگرام می‌دهد" not in text
