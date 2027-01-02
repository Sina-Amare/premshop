import re
from datetime import timedelta
from decimal import Decimal
from html import unescape
from math import ceil

import pytest
import time_machine
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Category, Plan, Product
from apps.core import support
from apps.core.formatting import format_jalali, format_toman, to_persian_digits
from apps.orders import holiday, selectors, services, telegram_panel
from apps.orders import status as order_status
from apps.orders.models import DiscountCode, Order, OrderItem, OrderSupportIdentifier
from apps.orders.tests.test_customer_claim import delivered
from apps.orders.tests.test_customer_input import waiting
from apps.orders.tests.test_delivery import deliver
from apps.orders.tests.test_input_clock import act
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_lifecycle_concurrency import separate_plan
from apps.orders.tests.test_paid_cancellation import cancel, paid_order, warn
from apps.orders.tests.test_replacement import claim, reject
from apps.payments.models import Refund
from apps.payments.services import record_manual_payment
from apps.payments.tests.test_refund_execution import execute

pytestmark = pytest.mark.django_db(transaction=True)

# The research note's state table: pill, badge, a fragment of the heading, and whether
# writing to support is the card's action (2026-11-11-status-clarity.md).
CASES = [
    ("unpaid", "در انتظار پرداخت", "time", "فرصت پرداخت دارید", True),
    ("overdue", "پایان مهلت پرداخت", "neutral", "پرداختی برای این سفارش ثبت نشد", False),
    ("queued", "در حال آماده‌سازی", "progress", "تحویل", False),
    ("late", "تأخیر در تحویل", "danger", "دیر شده است", True),
    ("paused", "در حال آماده‌سازی", "progress", "زمان تحویل پس از پایان تعطیلی مشخص می‌شود", False),
    ("waiting", "در انتظار اطلاعات شما", "time", "به اطلاعات شما نیاز داریم", True),
    ("delivered", "تحویل‌شده", "ok", "تحویل شد", False),
    ("claimed", "بررسی درخواست تعویض", "progress", "درخواست تعویض", False),
    ("rejected", "تحویل‌شده", "ok", "را رد کردیم", False),
    ("cancelled", "لغوشده", "danger", "لغو کردید", False),
    ("operator_cancelled", "لغوشده", "danger", "پشتیبانی این سفارش را", True),
    ("expired", "پایان مهلت پرداخت", "neutral", "پرداختی برای این سفارش ثبت نشد", False),
    ("owed", "در انتظار بازگشت وجه", "time", "به شماره‌ی کارت یا شبای شما", True),
    ("refunded", "بازگشت وجه انجام شد", "neutral", "به حسابتان برگشت", False),
    ("mixed", "در انتظار اطلاعات شما", "time", "به اطلاعات شما نیاز داریم", True),
    ("mixed_refund", "در انتظار بازگشت وجه", "time", "به شماره‌ی کارت یا شبای شما", True),
    ("empty", "لغوشده", "danger", "موردی در این سفارش نیست", False),
]


def order_for_state(buyer, plan, operator, state):
    if state == "empty":
        return Order.objects.create(user=buyer, subtotal=0, total_amount=0)
    lines = [services.OrderLine(plan, 2 if state in ("mixed", "mixed_refund") else 1)]
    if state in ("unpaid", "overdue", "expired", "cancelled", "operator_cancelled"):
        order = services.place_order(user=buyer, lines=lines)
        if state in ("overdue", "expired"):
            lapsed = timezone.now() - timedelta(minutes=1)
            Order.objects.filter(pk=order.pk).update(unpaid_expires_at=lapsed)
            if state == "expired":
                services.expire_unpaid_orders()
        elif state in ("cancelled", "operator_cancelled"):
            if state == "operator_cancelled":
                services.cancel_unpaid_order(order_id=order.pk, actor=operator, note="ناموجود")
            else:
                services.cancel_unpaid_order(order_id=order.pk, actor=buyer)
        return order
    order, items = paid_order(buyer, operator, lines)
    if state in ("waiting", "mixed"):
        act(services.request_input, items[0], operator)
    elif state == "mixed_refund":
        deliver(items[0], operator)
        cancel(items[1], operator)
    elif state == "late":
        OrderItem.objects.filter(pk=items[0].pk).update(
            due_at=timezone.now() - timedelta(minutes=5)
        )
    elif state == "paused":
        now = timezone.now()
        pause(items[0], due=now - timedelta(minutes=5), at=now - timedelta(hours=1))
    elif state in ("delivered", "claimed", "rejected"):
        deliver(items[0], operator)
        if state in ("claimed", "rejected"):
            claim(items[0], operator)
        if state == "rejected":
            reject(items[0], operator)
    elif state in ("owed", "refunded"):
        cancel(items[0], operator)
        if state == "refunded":
            execute(order, list(Refund.objects.filter(order_item__order=order)), operator)
    return order


def pause(item, *, due, at):
    """A queued item whose running delivery clock stopped at `at`, frozen on `due`."""
    assert OrderItem.objects.get(pk=item.pk).due_at is not None
    OrderItem.objects.filter(pk=item.pk).update(due_at=due, sla_paused_at=at)


def when(moment):
    """A deadline as the order page prints it."""
    local = timezone.localtime(moment)
    return f"{format_jalali(local)}، ساعت {to_persian_digits(local.strftime('%H:%M'))}"


def purchase_of(body):
    return section_of(body, "order-purchase")


def section_of(body, name):
    """One section of the order page, as the links above it name it."""
    return body.split(f'id="{name}"', 1)[1].split("</section>", 1)[0]


def rows_of(body):
    """The lines of an order with several, under its lead."""
    found = re.search(r'<ul class="order-rows">(.*?)</ul>', card_of(body), re.S)
    return [text(row) for row in re.findall(r"<li>(.*?)</li>", found[1], re.S)] if found else []


def said_of(body):
    """The lead's own words, without the lines under it."""
    return text(card_of(body).split('<ul class="order-rows">', 1)[0])


def page(client, buyer, order):
    client.force_login(buyer)
    return client.get(reverse("order-detail", args=[order.order_number])).content.decode()


def card_of(body):
    return body.split('id="order-next"', 1)[1].split("</section>", 1)[0]


def text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", html)).strip()


def headings(body, level):
    """The text of every heading of one level in the account area, footer excluded."""
    main = body.split('class="acct__main"', 1)[1].split("</main>", 1)[0]
    found = re.findall(rf"<h{level}[^>]*>(.*?)</h{level}>", main, re.S)
    return [text(found_text) for found_text in found]


def second_plan():
    category = Category.objects.create(name="دسته‌ی دوم", slug="second")
    product = Product.objects.create(
        category=category,
        name="سرویس دوم",
        slug="second",
        status=Product.Status.ACTIVE,
        warranty="days_7",
    )
    return Plan.objects.create(
        product=product,
        title="سه ماهه",
        sale_price=Decimal("300000"),
        cost_price=Decimal("150000"),
        duration_days=90,
        max_quantity=3,
        input_type=Plan.InputType.NONE,
        telegram_required=False,
    )


@pytest.mark.parametrize("state", [case[0] for case in CASES if case[-1]])
def test_a_card_asks_once_for_what_to_send_in_telegram(client, buyer, plan, operator, state):
    card = card_of(page(client, buyer, order_for_state(buyer, plan, operator, state)))
    # The button and the safety line name Telegram but ask for nothing.
    said = re.sub(
        r'<a class="btn[^"]*"[^>]*>.*?</a>|<p class="field__hint">.*?</p>', "", card, flags=re.S
    )
    sentences = re.findall(r"[^.؟]+[.؟]", text(said))
    asks = [one for one in sentences if "تلگرام" in one and re.search("بفرستید|پیام بدهید", one)]
    assert len(asks) == 1, asks
    if state in ("owed", "mixed_refund"):
        # Two numbers are asked for, so the promise names the one it counts from.
        assert "پس از دریافت شماره‌ی کارت یا شبا،" in text(said)


def test_the_copied_line_carries_the_order_number_and_the_panel_finds_its_identifier(
    client, buyer, plan, operator
):
    order = services.place_order(user=buyer, lines=[services.OrderLine(plan, 1)])
    # Every digit here is also in the identifier's alphabet, so only the line's words keep
    # the number from running into the identifier.
    Order.objects.filter(pk=order.pk).update(order_number=23456789)
    order.refresh_from_db()
    grouped = OrderSupportIdentifier.objects.get(order_id=order.pk).grouped_token
    copied = unescape(re.search(r'data-copy-text="([^"]+)"', page(client, buyer, order))[1])
    assert copied == f"سفارش ۲۳۴۵۶۷۸۹، شناسه‌ی پشتیبانی {grouped}"
    match = services.match_support_token
    assert match(order_id=order.pk, actor=operator, support_token=copied)
    assert match(order_id=order.pk, actor=operator, support_token=grouped)
    last = "3" if grouped[-1] == "2" else "2"
    wrong = copied[:-1] + last
    assert not match(order_id=order.pk, actor=operator, support_token=wrong)
    # Both forms ask for the customer's whole message, greeting and all; only its length is held.
    message = f"سلام وقت بخیر، سفارش من هنوز نرسیده، لطفاً پیگیری کنید. {copied} ممنون از شما"
    assert match(order_id=order.pk, actor=operator, support_token=message)
    assert not match(order_id=order.pk, actor=operator, support_token=copied + " " * 2000)
    other = services.place_order(
        user=User.objects.create_user("other@example.test"),
        lines=[services.OrderLine(plan, 1)],
    )
    assert not match(order_id=other.pk, actor=operator, support_token=copied)


@pytest.mark.parametrize("state,pill,badge,fragment,contact", CASES)
def test_each_state_shows_its_pill_its_fact_and_only_its_own_action(
    client, buyer, plan, operator, state, pill, badge, fragment, contact
):
    order = order_for_state(buyer, plan, operator, state)
    body = page(client, buyer, order)
    card = card_of(body)
    assert f'<span class="badge badge--{badge}"' in card and pill in card
    heading = re.search(r'id="order-next-title">(.*?)</h2>', card, re.S)
    assert heading and fragment in text(heading[1]), heading
    # Support sits in the card only when writing to it is the action.
    assert ("data-support-contact" in card) is contact
    assert "#order-help" not in card
    assert body.count('id="support-identifier"') <= 1
    assert "تماس بگیرید" not in body
    # A lapsed order is past cancelling, sweep or no sweep.
    assert ('name="confirm" value="yes">لغو سفارش<' in body) is (state == "unpaid")
    assert ("فعلاً نیازی نیست کاری انجام دهید." in card) is (
        state in ("queued", "paused", "claimed")
    )
    if state in ("overdue", "expired"):
        screen, _ = telegram_panel.render(buyer, f"o:{order.order_number}")
        assert ("لغو شد." in card) is (state == "expired")
        assert ("لغو شد." in screen) is (state == "expired")
    # A pill is read, never followed.
    assert not re.search(r'<a [^>]*class="badge', body)
    assert 'name="customer_input"' not in body
    for form in re.findall(r"<form\b.*?</form>", body, re.S):
        if "expected_event_id" in form:
            assert re.search(r'action="/account/orders/\d+/items/\d+/claim/#order-requests"', form)


@pytest.mark.parametrize("state,pill,badge,fragment,contact", CASES)
def test_page_headings_match_status_delivery_and_purchase_sections(
    client, buyer, plan, operator, state, pill, badge, fragment, contact
):
    order = order_for_state(buyer, plan, operator, state)
    body = page(client, buyer, order)
    assert headings(body, 1) == [f"سفارش {to_persian_digits(order.order_number)}"]
    titles = headings(body, 2)
    assert fragment in titles[0]
    delivered = any(item.delivered_at for item in order.items.all())
    # A review is asked for what the buyer has in hand, not while it is being replaced.
    review = ["نظر شما"] if state not in ("claimed",) else []
    own = ["اطلاعات تحویل", *review, "درخواست تعویض"] if delivered else []
    assert titles[1:] == [*own, "جزئیات و مبلغ خرید", "پیگیری سفارش", "پشتیبانی"]
    # Each section has its link, and the page says which one it opens with.
    nav = body.split('<nav class="order-nav"', 1)[1].split("</nav>", 1)[0]
    links = re.findall(r'<a href="#(order-[a-z]+)"( aria-current="true")?', nav)
    assert [name for name, _ in links] == [
        *(["order-delivery", "order-requests"] if own else []),
        "order-purchase",
        "order-tracking",
    ]
    first = "order-purchase" if not own else "order-delivery"
    if state in ("claimed", "rejected"):
        first = "order-requests"
    assert [name for name, current in links if current] == [first]
    assert re.findall(r'<section class="order-panel" id="([a-z-]+)"[^>]* data-open>', body) == [
        first
    ]


def test_a_cancelled_unpaid_order_says_where_to_turn_with_money_already_sent(
    client, buyer, plan, operator
):
    card = card_of(page(client, buyer, order_for_state(buyer, plan, operator, "cancelled")))
    assert "پرداختی برای آن ثبت نشده بود." in card
    assert "اگر مبلغی واریز کرده‌اید" in card and support.details()["telegram_url"] in card
    assert "دیدن سرویس‌ها" in card


def test_cancelling_warns_a_customer_who_has_already_sent_the_money(client, buyer, plan, operator):
    body = page(client, buyer, order_for_state(buyer, plan, operator, "unpaid"))
    box = body[body.index('id="order-cancel"') :]
    assert "اگر پول را واریز کرده‌اید، سفارش را لغو نکنید" in box[: box.index("</details>")]


def test_an_overdue_order_offers_a_new_order_and_no_payment(client, buyer, plan, operator):
    card = card_of(page(client, buyer, order_for_state(buyer, plan, operator, "overdue")))
    assert "ثبت سفارش جدید" in card and plan.product.get_absolute_url() in card
    assert "پرداخت آنلاین" not in card and "data-support-contact" not in card


def test_an_overdue_order_before_the_sweep_offers_no_cancel_and_tracks_as_lapsed(
    client, buyer, plan, operator
):
    order = order_for_state(buyer, plan, operator, "overdue")
    body = page(client, buyer, order)
    assert "پایان مهلت پرداخت" in body and 'id="order-cancel"' not in body
    tracking = client.get(reverse("order-tracking", args=[order.tracking_token]))
    assert "پایان مهلت پرداخت" in tracking.content.decode()
    assert "در انتظار پرداخت" not in tracking.content.decode()
    # The control: before its deadline the order may still be cancelled.
    unpaid = order_for_state(buyer, plan, operator, "unpaid")
    assert 'id="order-cancel"' in page(client, buyer, unpaid)


def test_supply_failure_shows_the_net_paid_amount_and_asks_for_a_card_in_the_customers_name(
    client, buyer, plan, operator
):
    DiscountCode.objects.create(code="SAVE", kind="fixed", value=50000)
    order, (item,) = paid_order(buyer, operator, [services.OrderLine(plan, 1)], "SAVE")
    cancel(item, operator)
    refund = Refund.objects.get(order_item__order=order)
    assert order.payments.get().amount == refund.amount == Decimal("150000")
    assert refund.status == Refund.Status.OWED
    body = page(client, buyer, order)
    card = card_of(body)
    figure = format_toman(refund.amount, with_unit=False)
    assert (
        figure in card
        and "خرید سرویس نمونه را لغو کردیم چون نتوانستیم آن را تهیه کنیم." in text(card)
    )
    assert "شماره‌ی کارت یا شبای حسابی به نام خودتان" in card and "تا یک روز کاری" in card
    assert "هیچ‌وقت رمز کارت یا رمز پویا را از شما نمی‌خواهد." in card
    owed_row = body.split('data-money="owed"', 1)[1].split("</div>", 1)[0]
    assert figure in owed_row


def test_a_refund_paid_shows_its_amount_and_date_but_never_where_it_went(
    client, buyer, plan, operator
):
    order = order_for_state(buyer, plan, operator, "refunded")
    refund = Refund.objects.get(order_item__order=order)
    body = page(client, buyer, order)
    assert format_toman(refund.amount, with_unit=False) in card_of(body)
    assert 'data-money="returned"' in body
    for staff_only in (refund.destination_last4, refund.bank_ref, "6037", "transfer-private"):
        assert staff_only not in body and to_persian_digits(staff_only) not in body


def test_cancelling_a_fully_discounted_item_keeps_the_other_purchase_in_preparation(
    client, buyer, plan, operator
):
    other = separate_plan(plan)
    code = DiscountCode.objects.create(code="SAVE", kind="fixed", value=200000, scope="selected")
    code.products.add(plan.product)
    order, (covered, paid) = paid_order(
        buyer, operator, [services.OrderLine(plan, 1), services.OrderLine(other, 1)], code.code
    )
    cancel(covered, operator)
    assert covered.paid_amount == 0
    assert paid.paid_amount == order.payments.get().amount == Decimal("200000")
    assert not Refund.objects.filter(order_item__order=order).exists()
    body = page(client, buyer, order)
    assert "در حال آماده‌سازی" in card_of(body)
    rows = rows_of(body)
    assert len(rows) == 2
    for product, label in (
        (plan.product.name, "لغوشده"),
        (other.product.name, "در حال آماده‌سازی"),
    ):
        row = next(row for row in rows if product in row)
        assert label in row
    assert 'data-money="paid"' in body and 'data-money="owed"' not in body


def test_a_queued_item_past_its_delivery_time_reads_as_late_and_points_to_support(
    client, buyer, plan, operator
):
    order = order_for_state(buyer, plan, operator, "queued")
    order.items.update(due_at=timezone.now() - timedelta(minutes=5))
    card = card_of(page(client, buyer, order))
    assert '<span class="badge badge--danger"' in card and "تأخیر در تحویل" in card
    assert "دیر شده است" in card and support.details()["telegram_url"] in card


def test_a_paused_item_reads_in_preparation_on_every_surface(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "paused")
    ready, late = "در حال آماده‌سازی", "تأخیر در تحویل"
    card = card_of(page(client, buyer, order))
    badge = re.search(r'<span class="badge[^"]*"[^>]*>(.*?)</span>', card, re.S)
    assert badge and text(badge[1]) == ready and late not in card
    listed = client.get(reverse("order-list")).content.decode()
    row = re.search(r'<a class="order-link"(.*?)</a>', listed, re.S)
    assert row and ready in text(row[1]) and late not in listed
    account = client.get(reverse("account")).content.decode()
    current = account.split('id="current-order-title"', 1)[1].split("</section>", 1)[0]
    assert ready in current and late not in current
    screen, _ = telegram_panel.render(buyer, f"o:{order.order_number}")
    assert (
        f"وضعیت</th><td><mark><b>{ready}</b></mark>" in screen
        and "زمان تحویل گذشته است" not in screen
    )
    invoice = client.get(reverse("order-invoice", args=[order.order_number]))
    assert invoice.context["invoice_data"]["status"] == ready


@pytest.mark.parametrize("minutes", [-5, 90])
def test_a_paused_item_shows_no_frozen_date_apology_or_hours(
    client, buyer, plan, operator, minutes
):
    now = timezone.now().replace(second=0, microsecond=0)
    with time_machine.travel(now, tick=False):
        order, items = paid_order(buyer, operator, [services.OrderLine(plan, 1)])
        frozen = now + timedelta(minutes=minutes)
        pause(items[0], due=frozen, at=now - timedelta(hours=1))
        card = text(card_of(page(client, buyer, order)))
    for false in ("دیر شده", "تحویل می‌دهیم", "پس از تأیید پرداخت", when(frozen)):
        assert false not in card, false
    assert "زمان تحویل پس از پایان تعطیلی مشخص می‌شود" in card
    assert support.details()["telegram_url"] not in card_of(page(client, buyer, order))


@pytest.mark.parametrize("state", ["queued", "waiting", "mixed"])
def test_holiday_order_page_explains_the_delivery_pause_and_keeps_the_input_deadline(
    client, buyer, plan, operator, state
):
    order = order_for_state(buyer, plan, operator, state)
    normal = card_of(page(client, buyer, order))
    opened = holiday.start(actor=operator, expected_latest=None)
    paused_body = page(client, buyer, order)
    paused = card_of(paused_body)
    assert ("data-holiday-delivery" in paused) == (state == "queued")
    assert ("data-holiday-delivery" in purchase_of(paused_body)) == (state == "mixed")
    assert "پس از دریافت اطلاعات، تا" not in paused
    if state != "queued":
        assert "پس از دریافت اطلاعات، تا" in normal
        item = order.items.get(status=OrderItem.Status.AWAITING_INPUT)
        deadline = format_jalali(services.input_last_day(item))
        assert deadline in normal and deadline in paused
    holiday.end(actor=operator, expected_open=opened.pk)
    resumed = card_of(page(client, buyer, order))
    assert "data-holiday-delivery" not in resumed
    assert ("پس از دریافت اطلاعات، تا" in resumed) == (state != "queued")


def test_a_paused_unit_and_running_units_of_one_plan_each_keep_their_own_line(
    client, buyer, plan, operator
):
    now = timezone.now().replace(second=0, microsecond=0)
    with time_machine.travel(now, tick=False):
        order, items = paid_order(buyer, operator, [services.OrderLine(plan, 3)])
        frozen, second, third = (now + timedelta(hours=hours) for hours in (10, 20, 30))
        pause(items[0], due=frozen, at=now - timedelta(hours=1))
        OrderItem.objects.filter(pk=items[1].pk).update(due_at=second)
        OrderItem.objects.filter(pk=items[2].pk).update(due_at=third)
        body = page(client, buyer, order)
        listed = client.get(reverse("order-list")).content.decode()
        screen, _ = telegram_panel.render(buyer, f"o:{order.order_number}")
        invoice = client.get(reverse("order-invoice", args=[order.order_number]))
    card = said_of(body)
    assert "تحویل می‌دهیم" not in card
    assert "زمان تحویل بخشی از خریدها پس از پایان تعطیلی مشخص می‌شود" in card
    assert (
        "زمان تحویل بخشی از خریدها پس از پایان تعطیلی مشخص می‌شود. فعلاً نیازی نیست کاری انجام دهید."
        in screen
    )
    rows = rows_of(body)
    assert len(rows) == 3 and sum("تحویل تا" in row for row in rows) == 2
    assert when(second) in card_of(body) and when(third) in card_of(body)
    assert when(frozen) not in body
    # Where no line prints a date, the three units stay one row.
    assert listed.count('class="order-link"') == 1 and "(۳ عدد)" in listed
    assert screen.count("سرویس</th>") == 1 and "تعداد: ۳" in screen
    lines = invoice.context["invoice_data"]["lines"]
    assert len(lines) == 1 and lines[0]["quantity"] == "۳"
    assert body.count('class="order-terms__item"') == 1


def test_an_input_wait_beside_paused_and_running_units_keeps_its_hours_and_their_dates(
    client, buyer, plan, operator
):
    now = timezone.now().replace(second=0, microsecond=0)
    with time_machine.travel(now, tick=False):
        lines = [services.OrderLine(plan, 2), services.OrderLine(second_plan(), 1)]
        order, items = paid_order(buyer, operator, lines)
        held, running = [item for item in items if item.plan_id == plan.pk]
        waiting = next(item for item in items if item.plan_id != plan.pk)
        act(services.request_input, waiting, operator)
        waiting.refresh_from_db()
        assert waiting.sla_paused_at is not None and waiting.due_at is not None
        frozen, due = now + timedelta(hours=30), now + timedelta(hours=20)
        pause(held, due=frozen, at=now - timedelta(hours=1))
        OrderItem.objects.filter(pk=running.pk).update(due_at=due)
        body = page(client, buyer, order)
    left = ceil((waiting.due_at - waiting.sla_paused_at).total_seconds() / 3600)
    card = said_of(body)
    assert "برای فعال‌سازی سرویس دوم به اطلاعات شما نیاز داریم" in card
    assert f"پس از دریافت اطلاعات، تا {to_persian_digits(max(1, left))} ساعت" in card
    rows = [row for row in rows_of(body) if "سرویس نمونه" in row]
    assert len(rows) == 2, rows
    assert [when(due) in row for row in rows if "تحویل تا" in row] == [True]
    assert when(frozen) not in body


def test_a_late_item_beside_a_paused_one_apologises_only_for_its_own_time(
    client, buyer, plan, operator
):
    now = timezone.now().replace(second=0, microsecond=0)
    with time_machine.travel(now, tick=False):
        items = two_products(buyer, plan, operator)
        overdue, frozen = now - timedelta(minutes=5), now - timedelta(hours=3)
        OrderItem.objects.filter(pk=items[0].pk).update(due_at=overdue)
        pause(items[1], due=frozen, at=now - timedelta(hours=4))
        body = page(client, buyer, items[0].order)
    card = card_of(body)
    said = said_of(body)
    assert '<span class="badge badge--danger"' in card and "تأخیر در تحویل" in said
    assert "تحویل سرویس نمونه دیر شده است" in said
    assert f"قرار بود تا {when(overdue)} تحویل بدهیم" in said
    assert "سرویس دوم" not in said and when(frozen) not in said
    assert when(frozen) not in body


def late_pair(buyer, plan, operator, first, second):
    """Two late products, each promised at its own time."""
    items = two_products(buyer, plan, operator)
    for item, due in zip(items, (first, second), strict=True):
        OrderItem.objects.filter(pk=item.pk).update(due_at=due)
    return items[0].order


def test_late_items_promised_at_different_times_each_keep_their_own_time(
    client, buyer, plan, operator
):
    now = timezone.now().replace(second=0, microsecond=0)
    with time_machine.travel(now, tick=False):
        earlier, later = now - timedelta(hours=3), now - timedelta(minutes=5)
        body = page(client, buyer, late_pair(buyer, plan, operator, earlier, later))
    said = said_of(body)
    assert "تأخیر در تحویل" in said and "تحویل سرویس نمونه، سرویس دوم دیر شده است" in said
    assert "زمان تحویل هر مورد را کنار نامش ببینید." in said
    # One date would promise the later product the earlier time.
    assert when(earlier) not in said and when(later) not in said
    for row, due in zip(rows_of(body), (earlier, later), strict=True):
        assert f"قرار بود تا {when(due)}" in row


def test_late_units_of_one_plan_promised_at_different_times_get_a_line_each(
    client, buyer, plan, operator
):
    now = timezone.now().replace(second=0, microsecond=0)
    with time_machine.travel(now, tick=False):
        order, items = paid_order(buyer, operator, [services.OrderLine(plan, 2)])
        earlier, later = now - timedelta(hours=3), now - timedelta(minutes=5)
        for item, due in zip(items, (earlier, later), strict=True):
            OrderItem.objects.filter(pk=item.pk).update(due_at=due)
        body = page(client, buyer, order)
    said = said_of(body)
    assert when(earlier) not in said
    # One product name, two purchases: the sentence must not say "each of them" of one name.
    assert "تحویل سرویس نمونه دیر شده است" in said
    assert "بابت تأخیر عذرخواهی می‌کنیم. زمان تحویل هر مورد" in said
    for row, due in zip(rows_of(body), (earlier, later), strict=True):
        assert f"قرار بود تا {when(due)}" in row


def test_late_items_promised_at_the_same_time_keep_the_dated_apology(client, buyer, plan, operator):
    now = timezone.now().replace(second=0, microsecond=0)
    with time_machine.travel(now, tick=False):
        due = now - timedelta(minutes=5)
        # Seconds apart, one printed minute: still one time.
        order = late_pair(buyer, plan, operator, due, due + timedelta(seconds=30))
        body = page(client, buyer, order)
    said = said_of(body)
    assert "تحویل سرویس نمونه، سرویس دوم دیر شده است" in said
    assert f"قرار بود تا {when(due)} تحویل بدهیم." in said
    assert "زمان تحویل هر مورد" not in said


def test_the_website_form_is_the_only_primary_action_while_every_awaited_item_takes_it(
    client, buyer, plan, operator
):
    order, _ = waiting(buyer, plan, operator)
    body = page(client, buyer, order)
    card = card_of(body)
    assert "data-support-contact" not in card and card.count("btn--primary") == 1
    # Support's identifier still has its one place, in the help beside the order.
    assert body.count("data-copy-support") == 1 and "data-copy-support" not in card
    assert "data-copy-support" in section_of(body, "order-help")


def test_an_order_without_an_identifier_asks_for_its_number_once_in_the_support_block(
    client, buyer, plan, operator
):
    order, _ = delivered(buyer, plan, operator)
    OrderSupportIdentifier.objects.filter(order=order).delete()
    body = page(client, buyer, order)
    said = text(section_of(body, "order-help"))
    assert said.count("شماره‌ی سفارش را برای پشتیبانی بفرستید.") == 1
    assert "شناسه" not in said.replace("اگر شناسه را نمی‌بینید", "")


def test_purchases_of_one_plan_are_numbered_where_each_has_a_box_of_its_own(
    client, buyer, plan, operator
):
    order, items = paid_order(buyer, operator, [services.OrderLine(plan, 2)])
    for item in items:
        deliver(item, operator)
    body = page(client, buyer, order)
    # Its delivery, its request and its review each print the pair once per purchase.
    assert body.count("مورد ۱ از ۲") == 3 and body.count("مورد ۲ از ۲") == 3
    single = page(client, buyer, paid_order(buyer, operator, [services.OrderLine(plan, 1)])[0])
    assert "مورد ۱ از" not in single


def test_a_claim_reason_is_labelled_as_the_buyers_own_report(client, buyer, plan, operator):
    order, (item, _) = paid_order(buyer, operator, [services.OrderLine(plan, 2)])
    deliver(item, operator)
    claim(item, operator)
    asked = section_of(page(client, buyer, order), "order-requests")
    assert re.search(r"<b>درخواست شما</b><span data-claim-reason>[^<]+</span>", asked)


def test_a_paid_purchase_cancelled_with_no_refund_says_so_on_the_page_and_in_the_bot(
    client, buyer, plan, operator
):
    order, (item,) = paid_order(buyer, operator, [services.OrderLine(plan, 1)])
    OrderItem.objects.filter(pk=item.pk).update(
        status=OrderItem.Status.CANCELLED, cancel_reason=OrderItem.CancelReason.OPERATOR
    )
    screen, _ = telegram_panel.render(buyer, f"o:{order.order_number}")
    for said in (text(card_of(page(client, buyer, order))), screen):
        assert "این خرید بازگشت وجهی ندارد" in said and "مبلغی برای بازگشت" not in said


def test_each_product_name_in_a_sentence_is_an_isolate_of_its_own(client, buyer, plan, operator):
    """One isolate around «Claude Pro، Apple Gift Card» ran left to right and showed the
    second product first to a reader of the Persian sentence."""
    plan.product.name = "Claude Pro"
    plan.product.save()
    other = second_plan()
    other.product.name = "Apple Gift Card"
    other.product.save()
    order, items = paid_order(
        buyer, operator, [services.OrderLine(plan, 1), services.OrderLine(other, 1)]
    )
    names = "<bdi>Claude Pro</bdi>، <bdi>Apple Gift Card</bdi>"
    overdue = timezone.now() - timedelta(minutes=5)
    OrderItem.objects.filter(order=order).update(due_at=overdue)
    assert f"تحویل {names} دیر شده است" in card_of(page(client, buyer, order))
    for item in items:
        cancel(item, operator)
    assert f"خرید {names} را لغو کردیم" in card_of(page(client, buyer, order))


def test_a_late_line_keeps_its_time_when_the_order_leads_with_something_else(
    client, buyer, plan, operator
):
    now = timezone.now().replace(second=0, microsecond=0)
    with time_machine.travel(now, tick=False):
        items = two_products(buyer, plan, operator)
        overdue = now - timedelta(minutes=5)
        OrderItem.objects.filter(pk=items[0].pk).update(due_at=overdue)
        act(services.request_input, items[1], operator)
        body = page(client, buyer, items[0].order)
    assert "در انتظار اطلاعات شما" in said_of(body) and when(overdue) not in said_of(body)
    late = next(row for row in rows_of(body) if "سرویس نمونه" in row)
    assert f"قرار بود تا {when(overdue)}" in late


def test_a_delivered_item_names_its_subscription_and_warranty_ends(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "delivered")
    end = timezone.localdate() + timedelta(days=30)
    order.items.update(expires_at=end)
    card = card_of(page(client, buyer, order))
    warranty = format_jalali(order_status.warranty_last_day(order.items.get()))
    assert f"<dt>پایان اشتراک</dt><dd>{format_jalali(end)}</dd>" in card
    assert f"<dt>پایان گارانتی</dt><dd>{warranty}</dd>" in card
    assert "data-support-contact" not in card


def test_the_help_beside_the_order_holds_the_identifier_once(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "delivered")
    order.items.update(expires_at=timezone.localdate() + timedelta(days=30))
    body = page(client, buyer, order)
    record = section_of(body, "order-help")
    token = order.support_identifier.grouped_token
    assert token in record and 'data-copy-select="support-identifier-help"' in record
    assert "شناسه‌ی پشتیبانی را در تلگرام بفرستید" in text(record)
    assert body.count("data-copy-support") == 1
    # Where writing to support is the action, the lead holds it and the help does not repeat it.
    other = User.objects.create_user("late@example.test")
    body = page(client, other, order_for_state(other, plan, operator, "late"))
    assert "data-copy-support" in card_of(body) and body.count("data-copy-support") == 1


def test_a_delivered_item_past_its_warranty_says_its_requests_are_over(
    client, buyer, plan, operator
):
    with time_machine.travel(timezone.now() - timedelta(days=10), tick=False):
        order = order_for_state(buyer, plan, operator, "delivered")
    assert order.items.get().warranty_ends_on < timezone.localdate()
    body = page(client, buyer, order)
    asked = section_of(body, "order-requests")
    assert "مهلت درخواست تعویض گذشته است" in asked and "<form" not in asked
    assert "data-copy-support" in section_of(body, "order-help")


def two_products(buyer, plan, operator):
    lines = [services.OrderLine(plan, 1), services.OrderLine(second_plan(), 1)]
    return paid_order(buyer, operator, lines)[1]


def line_money(body):
    return [
        text(found) for found in re.findall(r"<small data-line-money>(.*?)</small>", body, re.S)
    ]


def test_two_refunds_owed_name_each_product_with_its_own_reason_and_amount(
    client, buyer, plan, operator
):
    with time_machine.travel(timezone.now() - timedelta(days=22), tick=False):
        items = two_products(buyer, plan, operator)
        act(services.request_input, items[1], operator)
    items[1].refresh_from_db()
    warn(items[1])
    cancel(items[0], operator)
    cancel(items[1], operator, reason=OrderItem.CancelReason.INPUT_TIMEOUT)
    body = page(client, buyer, items[0].order)
    card = text(card_of(body))
    assert format_toman(Decimal(500000), with_unit=False) in card
    assert "خرید سرویس نمونه را لغو کردیم چون نتوانستیم آن را تهیه کنیم." in card
    assert (
        "خرید سرویس دوم را لغو کردیم چون اطلاعات فعال‌سازی تا پایان مهلت به دستمان نرسید." in card
    )
    lines = line_money(body)
    assert len(lines) == 2
    for amount in (200000, 300000):
        assert any(format_toman(Decimal(amount), with_unit=False) in line for line in lines)


def test_refunds_sent_on_different_days_each_keep_their_own_day(client, buyer, plan, operator):
    earlier = timezone.now() - timedelta(days=10)
    with time_machine.travel(earlier, tick=False):
        items = two_products(buyer, plan, operator)
        cancel(items[0], operator)
        cancel(items[1], operator)
        execute(items[0].order, [Refund.objects.get(order_item=items[0])], operator)
    execute(items[0].order, [Refund.objects.get(order_item=items[1])], operator)
    body = page(client, buyer, items[0].order)
    card = said_of(body)
    days = {200000: format_jalali(earlier), 300000: format_jalali(timezone.now())}
    assert not any(day in card for day in days.values())
    lines = line_money(body)
    for amount, day in days.items():
        assert any(
            format_toman(Decimal(amount), with_unit=False) in line and day in line for line in lines
        ), lines


def test_details_awaited_for_two_products_promise_the_longer_time(client, buyer, plan, operator):
    items = two_products(buyer, plan, operator)
    for item, hours in zip(items, (2, 24), strict=True):
        act(services.request_input, item, operator)
        OrderItem.objects.filter(pk=item.pk).update(
            due_at=None,
            sla_paused_at=None,
            product_snapshot={**item.product_snapshot, "delivery_hours": hours},
        )
    card = text(card_of(page(client, buyer, items[0].order)))
    assert "تا ۲۴ ساعت" in card and "تا ۲ ساعت" not in card


def test_products_delivered_weeks_apart_each_keep_their_own_dates(client, buyer, plan, operator):
    items = two_products(buyer, plan, operator)
    for item in items:
        deliver(item, operator)
    weeks_ago = timezone.now() - timedelta(days=20)
    OrderItem.objects.filter(pk=items[0].pk).update(
        delivered_at=weeks_ago, expires_at=timezone.localdate() + timedelta(days=10)
    )
    OrderItem.objects.filter(pk=items[1].pk).update(
        expires_at=timezone.localdate() + timedelta(days=90)
    )
    body = page(client, buyer, items[0].order)
    # One date cannot speak for both.
    assert not re.search("[۰-۹]", said_of(body))
    for row, days in zip(rows_of(body), (10, 90), strict=True):
        assert f"پایان اشتراک: {format_jalali(timezone.localdate() + timedelta(days))}" in row
    OrderItem.objects.filter(order=items[0].order).update(expires_at=None)
    rows = rows_of(page(client, buyer, items[0].order))
    for row, day in zip(rows, (weeks_ago, timezone.now()), strict=True):
        assert f"تحویل در {format_jalali(day)}" in row


def test_a_replacement_request_and_its_rejection_carry_their_dates(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "claimed")
    today = format_jalali(timezone.now())
    asked = text(section_of(page(client, buyer, order), "order-requests"))
    assert f"در حال بررسی{today}" in asked and "رد شد" not in asked
    reject(order.items.get(), operator)
    asked = text(section_of(page(client, buyer, order), "order-requests"))
    assert f"رد شد{today}" in asked and "پاسخ پشتیبانی" in asked


def test_tracking_and_the_order_page_agree_on_a_lapsed_payment_window(
    client, buyer, plan, operator
):
    order = order_for_state(buyer, plan, operator, "expired")
    body = client.get(reverse("order-tracking", args=[order.tracking_token])).content.decode()
    assert "پایان مهلت پرداخت" in body and "لغوشده" not in body


def test_a_late_payment_reads_as_paid_and_in_hand_on_the_customers_pages(
    client, buyer, plan, operator
):
    order = order_for_state(buyer, plan, operator, "expired")
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="ref"
    )
    client.force_login(buyer)
    for address in (
        reverse("order-detail", args=[order.order_number]),
        reverse("order-tracking", args=[order.tracking_token]),
    ):
        body = client.get(address).content.decode()
        assert "در حال آماده‌سازی" in body and "پایان مهلت پرداخت" not in body
        # The newest first.
        history = body.split('<ol class="order-track"', 1)[1].split("</ol>", 1)[0]
        assert history.index("پرداخت تأیید شد") < history.index("لغو شد")


def test_the_bot_says_where_to_send_a_card_number_and_warns_about_codes(buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "owed")
    screen, _ = telegram_panel.render(buyer, f"o:{order.order_number}")
    assert support.details()["telegram"] in screen
    assert "هیچ‌وقت رمز کارت یا رمز پویا را از شما نمی‌خواهد." in screen


def test_the_account_card_finds_an_open_order_behind_many_newer_closed_ones(buyer, plan, operator):
    owed = order_for_state(buyer, plan, operator, "owed")
    for _ in range(21):
        order_for_state(buyer, plan, operator, "empty")
    assert selectors.current_order(buyer) == owed


def test_tracking_shows_pills_but_never_money(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "owed")
    refund = Refund.objects.get(order_item__order=order)
    body = client.get(reverse("order-tracking", args=[order.tracking_token])).content.decode()
    assert '<span class="badge badge--danger"' in body and "لغوشده" in body
    assert format_toman(refund.amount, with_unit=False) not in body
    assert "شبا" not in body


@pytest.mark.parametrize("state", ["mixed_refund", "mixed", "owed", "queued", "paused"])
def test_the_page_the_list_the_account_card_and_the_bot_lead_with_the_same_state(
    client, buyer, plan, operator, state
):
    order = order_for_state(buyer, plan, operator, state)
    badge = re.search(
        r'<span class="badge[^"]*"[^>]*>(.*?)</span>', card_of(page(client, buyer, order)), re.S
    )
    assert badge
    label = text(badge[1])
    listed = client.get(reverse("order-list")).content.decode()
    row = re.search(r'<a class="order-link"(.*?)</a>', listed, re.S)
    assert row and label in text(row[1])
    account = client.get(reverse("account")).content.decode()
    assert label in account.split('id="current-order-title"', 1)[1].split("</section>", 1)[0]
    screen, _ = telegram_panel.render(buyer, f"o:{order.order_number}")
    assert f"وضعیت</th><td><mark><b>{label}</b></mark>" in screen


def test_order_detail_keeps_its_sections_in_reading_order(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "unpaid")
    Order.objects.filter(pk=order.pk).update(
        policy_snapshot={"terms": {"title": "قوانین فروشگاه", "body": "متن ثبت‌شده"}}
    )
    body = page(client, buyer, order)
    positions = [
        body.index(marker)
        for marker in (
            'id="order-next"',
            'id="order-purchase"',
            'id="order-conditions"',
            'id="order-tracking"',
            'id="order-history"',
            'id="order-help"',
        )
    ]
    assert positions == sorted(positions)
    assert reverse("order-tracking", args=[order.tracking_token]) in body
    assert reverse("order-invoice", args=[order.order_number]) in body
    assert order.support_identifier.grouped_token in body
    assert "متن ثبت‌شده" in body
    assert body.count("data-order-total") == 1


def test_subtotal_row_appears_only_beside_a_discount(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "unpaid")
    body = page(client, buyer, order)
    assert "جمع کل" not in body
    assert body.count("data-order-total") == 1
    Order.objects.filter(pk=order.pk).update(
        discount_amount=Decimal("10000"),
        total_amount=order.total_amount - Decimal("10000"),
        discount_snapshot={"code": "SAVE"},
    )
    body = page(client, buyer, order)
    assert "جمع کل" in body and "تخفیف" in body and "SAVE" in body
    assert body.count("data-order-total") == 1


def test_product_terms_and_shop_pages_share_one_disclosure(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "unpaid")
    Order.objects.filter(pk=order.pk).update(
        policy_snapshot={"terms": {"title": "قوانین فروشگاه", "body": "متن ثبت‌شده"}}
    )
    body = page(client, buyer, order)
    assert body.count("<summary>شرایط هنگام خرید</summary>") == 1
    assert "شرایط زمان خرید" not in body and 'id="order-policies"' not in body
    outside, inside = body.split('id="order-conditions"', 1)
    inside = inside.split('id="order-cancel"', 1)[0]
    assert "گارانتی" not in outside and "گارانتی" in inside
    assert "قوانین فروشگاه" in inside and "متن ثبت‌شده" in inside
    assert plan.product.name in inside


def test_the_purchase_lists_each_product_once_with_its_own_sum(client, buyer, plan, operator):
    order = services.place_order(
        user=buyer, lines=[services.OrderLine(plan, 2), services.OrderLine(second_plan(), 1)]
    )
    found = re.findall(
        r'<article class="order-bought">(.*?)</article>',
        purchase_of(page(client, buyer, order)),
        re.S,
    )
    bought = [text(one) for one in found]
    assert len(bought) == 2
    assert "سرویس نمونه" in bought[0] and "۲ عدد" in bought[0] and "قیمت واحد" in bought[0]
    assert format_toman(plan.sale_price * 2, with_unit=False) in bought[0]
    assert "سرویس دوم" in bought[1] and "عدد" not in bought[1]
    assert format_toman(Decimal(300000), with_unit=False) in bought[1]


def test_one_refund_is_stated_by_the_card_and_the_totals_not_again_on_its_line(
    client, buyer, plan, operator
):
    order = order_for_state(buyer, plan, operator, "mixed_refund")
    body = page(client, buyer, order)
    purchase = purchase_of(body)
    assert "data-line-money" not in purchase and len(line_money(body)) == 1
    assert 'data-money="owed"' in purchase and "شبای شما" in said_of(body)


def test_the_tracking_link_can_be_copied_whole(client, buyer, plan, operator, settings):
    order = order_for_state(buyer, plan, operator, "unpaid")
    link = settings.SITE_URL + reverse("order-tracking", args=[order.tracking_token])

    tracking = section_of(page(client, buyer, order), "order-tracking")

    assert f'data-copy-text="{link}"' in tracking and ">کپی لینک</span></button>" in tracking


def trail(body):
    """The breadcrumb nav, as its links and the one step that marks the page."""
    nav = re.search(r'<nav class="crumbs".*?</nav>', body, re.S).group(0)
    links = re.findall(r'<a [^>]*href="([^"]+)"', nav)
    current = [
        text(step) for step in re.findall(r'<span aria-current="page">(.*?)</span>', nav, re.S)
    ]
    return links, current


def test_the_account_trail_links_each_step_and_marks_the_page_it_is(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "unpaid")
    number = to_persian_digits(order.order_number)
    home = ["/"]

    links, current = trail(page(client, buyer, order))
    assert links == home + [reverse("account"), reverse("order-list")]
    assert current == [f"سفارش {number}"]

    listing = client.get(reverse("order-list")).content.decode()
    links, current = trail(listing)
    assert links == home + [reverse("account")] and current == ["سفارش‌ها"]

    profile = client.get(reverse("account")).content.decode()
    links, current = trail(profile)
    assert links == home and current == ["حساب کاربری"]


def test_a_buyer_with_no_phone_is_named_by_the_email_in_the_account_menu(client, buyer):
    client.force_login(buyer)
    body = client.get(reverse("order-list")).content.decode()
    who = re.search(r'<span class="acct__email" title="([^"]*)">(.*?)</span>', body, re.S)
    assert who and who.group(1) == str(buyer) and buyer.email in who.group(2)
