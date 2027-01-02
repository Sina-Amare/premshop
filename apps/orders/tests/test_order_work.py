"""The order page is where all of an order's work is done: what stands open on it, what a refused
form keeps, what opens by itself and what never does."""

import re

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.core.formatting import panel_moment
from apps.core.templatetags.fa import panel_toman
from apps.orders import services
from apps.orders.models import ClaimDetail, CredentialAccessLog, Delivery, OrderItem
from apps.orders.services import OrderLine
from apps.orders.tests.test_delivery import (
    VALUE,
    deliver,
    delivery_url,
    form_data,
    queued,
    staff_with,
)
from apps.orders.tests.test_input_clock import act, event_id, purchase
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_order_steps import open_work, order_page
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.orders.tests.test_replacement import ANSWER, REJECTION, claim, delivered, reject
from apps.orders.tests.test_request_answers import WORDS, ask

pytestmark = pytest.mark.django_db(transaction=True)

GMAIL = "target@example.test"
ONE = re.compile(r'action="([^"]+)" data-swap="[^"]+" data-auto')


def on_gmail(buyer, plan, operator):
    return purchase(buyer, plan, operator, telegram=False, kind="email", at=timezone.now())


def item_url(item, action):
    return reverse("admin:orders_order_item_action", args=[item.order_id, item.pk, action])


def input_url(item, action):
    return reverse("admin:orders_order_input_action", args=[item.order_id, item.pk, action])


def reveal(name, item):
    return reverse(f"admin:orders_order_reveal_{name}", args=[item.order_id, item.pk])


# --- what opens by itself


def test_only_what_the_open_work_needs_opens_by_itself(client, buyer, plan, operator):
    """The Gmail the delivery is for and the words a request is made of. A delivered account waits
    for a press, and so does everything that belongs to no open work."""
    order, item = on_gmail(buyer, plan, operator)
    client.force_login(operator)

    def opens():
        body = client.get(order_page(order)).content.decode()
        for secret in (GMAIL, VALUE, WORDS):
            assert secret not in body
        return ONE.findall(body)

    assert opens() == [reveal("customer_input", item)]
    deliver(item, operator)
    assert opens() == []
    item.refresh_from_db()
    ask(item, buyer)
    assert opens() == [reveal("claim_detail", item)]
    # Drawing the page opened nothing: a log row is written by the press the script makes.
    assert not CredentialAccessLog.objects.exists()


def test_nothing_opens_by_itself_for_staff_who_cannot_do_the_work(client, buyer, plan, operator):
    order, _ = on_gmail(buyer, plan, operator)
    _, item = delivered(buyer, plan, operator)
    ask(item, buyer)
    client.force_login(staff_with("view_order", "view_orderitem"))
    for page in (order_page(order), order_page(item.order)):
        assert not ONE.findall(client.get(page).content.decode())


def test_the_words_of_each_request_open_alone_and_never_with_the_answer(
    client, buyer, plan, operator
):
    _, item = delivered(buyer, plan, operator)
    first = ask(item, buyer, detail="اولی").events.latest("pk").pk
    reject(item, operator)
    second = ask(item, buyer, detail="دومی").events.latest("pk").pk
    client.force_login(staff_with("view_order"))
    assert client.post(reveal("claim_detail", item), {"claim": first}).status_code == 403
    assert not CredentialAccessLog.objects.exists()
    client.force_login(operator)
    for asked, here, other in ((first, "اولی", "دومی"), (second, "دومی", "اولی")):
        answer = client.post(reveal("claim_detail", item), {"claim": asked})
        body = answer.content.decode()
        assert here in body and other not in body and ANSWER not in body
        assert "no-store" in answer["Cache-Control"]
        assert answer["Content-Encoding"] == "identity"
    assert [row.target for row in CredentialAccessLog.objects.all()] == ["claim_detail"] * 2
    # A request of somebody else's order is none of this one's.
    _, foreign = delivered(buyer, plan, operator)
    stolen = ask(foreign, buyer, detail="مال دیگری").events.latest("pk").pk
    body = client.post(reveal("claim_detail", item), {"claim": stolen}).content.decode()
    assert "مال دیگری" not in body and CredentialAccessLog.objects.count() == 2


# --- what a refused form keeps


def test_a_rejection_without_an_answer_comes_back_open_with_what_was_typed(
    client, buyer, plan, operator
):
    _, item = delivered(buyer, plan, operator)
    claim(item, operator)
    before = item.events.count()
    client.force_login(operator)
    data = {"expected_event_id": event_id(item), "answer": "  ", "note": REJECTION}
    answer = client.post(item_url(item, "reject"), data)
    assert answer.status_code == 400
    form = answer.content.decode().split(f'action="{item_url(item, "reject")}"', 1)[1]
    form = form.split("</form>", 1)[0]
    assert REJECTION in form and 'aria-invalid="true"' in form
    assert re.search(r'id="answer-reject" checked', answer.content.decode())
    assert item.events.count() == before and not ClaimDetail.objects.exists()

    client.post(item_url(item, "reject"), {**data, "answer": ANSWER})
    item.refresh_from_db()
    assert item.status == "DELIVERED" and ClaimDetail.objects.get().answer == ANSWER
    page = client.get(order_page(item.order)).content.decode()
    requests = page.split('id="order-requests"', 1)[1].split('id="order-money"', 1)[0]
    assert ANSWER in requests and REJECTION in requests
    # What is only for the shop is not on the customer's page.
    client.force_login(buyer)
    body = client.get(reverse("order-detail", args=[item.order.order_number])).content.decode()
    assert REJECTION not in body


def test_the_records_list_every_request_but_the_one_being_answered(client, buyer, plan, operator):
    _, items = paid_order(buyer, operator, [OrderLine(plan, 2)])
    for item in items:
        deliver(item, operator)
    claim(items[0], operator)
    reject(items[0], operator)
    claim(items[1], operator)
    client.force_login(operator)
    page = client.get(order_page(items[1].order), {"item": items[1].pk}).content.decode()
    requests = page.split('id="order-requests"', 1)[1].split('id="order-money"', 1)[0]
    assert requests.count("order-requests__head") == 1
    assert "رد شد" in requests and "در انتظار پاسخ شما" not in requests
    # A request that waits while other work is open is still told.
    claim(items[0], operator)
    page = client.get(order_page(items[1].order), {"item": items[1].pk}).content.decode()
    requests = page.split('id="order-requests"', 1)[1].split('id="order-money"', 1)[0]
    assert requests.count("در انتظار پاسخ شما") == 1


def test_an_order_whose_answer_cannot_be_read_still_opens(client, buyer, plan, operator, settings):
    _, item = delivered(buyer, plan, operator)
    claim(item, operator)
    reject(item, operator)
    client.force_login(operator)
    settings.FIELD_ENCRYPTION_KEY = ""
    page = client.get(order_page(item.order))
    body = page.content.decode()
    assert page.status_code == 200 and "الان نمی‌توانیم آن را نشان بدهیم." in body
    assert ANSWER not in body and REJECTION in body


# --- details that came by chat


def test_the_receipt_keeps_a_gmail_that_came_by_chat_and_refuses_a_bad_one(
    client, buyer, plan, operator
):
    order, item = on_gmail(buyer, plan, operator)
    arrived = OrderItem.objects.get(pk=item.pk).input_received_at
    act(services.request_input, item, operator, question="این جیمیل پیدا نشد.")
    client.force_login(operator)
    assert 'name="corrected"' in open_work(client, order)
    data = {"expected_event_id": event_id(item), "corrected": "not an email"}
    answer = client.post(input_url(item, "resume"), data)
    assert answer.status_code == 400
    box = re.search(r'<input id="corrected"[^>]*>', answer.content.decode())[0]
    assert 'value="not an email"' in box and 'aria-invalid="true"' in box
    later = client.post(
        input_url(item, "resume"), {**data, "corrected": "new@example.test"}, follow=True
    )
    item.refresh_from_db()
    assert item.status == "QUEUED" and item.customer_input == "new@example.test"
    # The clock counts from the first time; what the operator reads is the last one.
    assert item.input_received_at == arrived
    moved = item.events.latest("pk").created_at
    assert f"آخرین دریافت: {panel_moment(moved)}" in later.content.decode()
    assert "new@example.test" not in later.content.decode()


def test_a_password_is_never_asked_for_in_the_panel(client, buyer, plan, operator):
    """What is settled in the chat may be a password, so its receipt has no box to type it in."""
    order, _ = purchase(buyer, plan, operator, telegram=True, at=timezone.now())
    client.force_login(operator)
    work = open_work(client, order)
    assert 'name="corrected"' not in work
    assert "رمز یا کد ورودی را که مشتری در تلگرام می‌فرستد، در پنل ننویسید." in work


# --- the order of requests


def test_requests_go_by_the_time_they_were_made_and_the_next_one_opens_its_own_product(
    client, buyer, plan, operator
):
    """An order bought long ago may hold the newest request, and an order may hold two."""
    _, both = paid_order(buyer, operator, [OrderLine(plan, 2)])
    _, single = paid_order(buyer, operator, [OrderLine(plan, 1)])
    for item in (*both, *single):
        deliver(item, operator)
    claim(single[0], operator, reason="details_failed")
    claim(both[1], operator, reason="stopped_early")
    claim(both[0], operator, reason="details_failed")
    client.force_login(operator)
    queue = reverse("admin:orders_order_changelist") + "?tab=claims"
    rows = client.get(queue)
    assert [order.pk for order in rows.context["cl"].result_list] == [
        single[0].order_id,
        both[0].order_id,
    ]
    first = client.get(order_page(single[0].order), {"return_to": queue})
    onward = first.context["next_order"]["url"]
    assert f"item={both[1].pk}" in onward
    page = client.get(onward)
    # Each product is asked about with its own reason.
    assert page.context["work"]["item"].pk == both[1].pk
    assert page.context["work"]["claim"].claim_reason == "stopped_early"
    other = client.get(order_page(both[0].order), {"item": both[0].pk, "return_to": queue})
    assert other.context["work"]["claim"].claim_reason == "details_failed"
    # The open one is told over its answers, and the records tell the other.
    assert [request.item.pk for request in other.context["requests"]] == [both[1].pk]


# --- addresses


def test_every_old_address_opens_the_order_with_its_work_or_says_it_is_over(
    client, buyer, plan, operator
):
    order, items = paid_order(buyer, operator, [OrderLine(plan, 3)])
    waiting, asked, owed = items
    deliver(asked, operator)
    claim(asked, operator)
    cancel(owed, operator)
    client.force_login(operator)
    refund = reverse("admin:orders_order_execute_refunds", args=[order.pk])
    for address, item, kind in (
        (delivery_url(waiting), waiting, "deliver"),
        (delivery_url(asked), asked, "replace"),
        (refund, owed, "refund"),
    ):
        page = client.get(address)
        assert page.status_code == 200 and page.context["job"].kind == kind
        assert page.context["job"].line.item.pk == item.pk
    for action in ("claim", "reject", "delay", "cancel"):
        page = client.get(item_url(asked, action))
        assert page.status_code == 302 and page.url == f"{order_page(order)}?item={asked.pk}"
    for name in ("customer_input", "delivery", "claim_detail"):
        page = client.get(reveal(name, asked))
        assert page.status_code == 302 and page.url == order_page(order)
    # Recorded, perhaps from another tab: the address says so in one line and opens no form for it.
    deliver(waiting, operator)
    page = client.get(delivery_url(waiting), follow=True)
    assert page.redirect_chain == [(order_page(order), 302)]
    body = page.content.decode()
    assert "این محصول تحویل داده شده است." in body
    assert f'action="{delivery_url(waiting)}"' not in body
    assert not CredentialAccessLog.objects.exists()


def test_a_search_for_an_identifier_offers_the_lookup(client, buyer, plan, operator):
    order, _ = queued(buyer, plan, operator)
    client.force_login(operator)
    listing = reverse("admin:orders_order_changelist")
    token = order.support_identifier.grouped_token
    body = client.get(listing, {"q": token}).content.decode()
    lookup = reverse("admin:orders_order_support_lookup")
    form = body.split(f'<form method="post" action="{lookup}"', 1)[1].split("</form>", 1)[0]
    found = re.search(r'name="support_token" value="([^"]+)"', form)[1]
    assert f"سفارش {order.order_number}" in client.post(
        lookup, {"support_token": found}
    ).content.decode().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))
    assert (
        lookup
        not in client.get(listing, {"q": "zzz"}).content.decode().split("order-queue-empty", 1)[1]
    )


# --- its cost


def test_the_page_costs_the_same_however_long_its_story(client, buyer, plan, operator):
    """A product refused and asked about again and again adds rows to the page and no query."""
    client.force_login(operator)
    _, short = delivered(buyer, plan, operator)
    claim(short, operator)
    other = User.objects.create_user("second@example.test")
    plan.max_quantity = 3
    plan.save()
    _, items = paid_order(other, operator, [OrderLine(plan, 3)])
    for item in items:
        deliver(item, operator)
    for _ in range(3):
        for item in items:
            claim(item, operator)
            reject(item, operator)
    claim(items[0], operator)
    asked = []
    for item in (short, items[0]):
        client.get(order_page(item.order))  # what is asked once, such as a content type
        with CaptureQueriesContext(connection) as queries:
            assert client.get(order_page(item.order)).status_code == 200
        asked.append(len(queries))
    # The shop's answers are read once for the order, and the short story holds none.
    assert asked[1] <= asked[0] + 1 and asked[1] <= 23, asked


# --- typed for one product, never recorded on another


def delivery_form_of(body):
    return body.split('data-part="delivery"', 1)[1].split("</form>", 1)[0]


def test_what_was_typed_for_one_product_never_fills_the_form_of_the_next(
    client, buyer, plan, operator
):
    """Another tab had delivered the first product, and the page opened the second with the first
    one's login in its boxes: one more press and the customer had the wrong account."""
    order, (first, second) = paid_order(buyer, operator, [OrderLine(plan, 2)])
    client.force_login(operator)
    typed = {**form_data(first, "preview"), "value_1": "LOGIN-OF-THE-FIRST"}
    deliver(first, operator)
    for step in ("preview", "confirm"):
        page = client.post(delivery_url(first), {**typed, "step": step})
        body = page.content.decode()
        assert page.status_code == 400 and "LOGIN-OF-THE-FIRST" not in body
        assert page.context["work"]["item"].pk == second.pk
        # A form that was already confirmed is told what became of it, and the other that it cannot.
        assert ("قبلاً تحویل شده" if step == "confirm" else "نمی‌توانید") in page.context["error"]
        assert f"/items/{second.pk}/deliver/" in delivery_form_of(body)
    assert Delivery.objects.count() == 1

    deliver(second, operator)
    claim(first, operator)
    claim(second, operator)
    event = event_id(first)
    reject(first, operator)
    page = client.post(
        item_url(first, "reject"), {"expected_event_id": event, "answer": "ANSWER-TO-THE-FIRST"}
    )
    body = page.content.decode()
    assert page.status_code == 400 and "ANSWER-TO-THE-FIRST" not in body
    assert page.context["work"]["item"].pk == second.pk and page.context["error"]
    second.refresh_from_db()
    assert second.status == "REPLACEMENT_REQUESTED"
    assert order.items.count() == 2


def test_a_delivery_refused_because_the_order_moved_can_be_recorded_on_the_next_press(
    client, buyer, plan, operator
):
    """The form came back with the old number, so what was typed could never be recorded."""
    _, item = queued(buyer, plan, operator)
    client.force_login(operator)
    typed = form_data(item, "preview")
    act(services.delay_supply, item, operator, hours=24, note="دیرتر می‌رسد")
    refused = client.post(delivery_url(item), typed)
    body = delivery_form_of(refused.content.decode())
    assert refused.status_code == 400 and VALUE in body
    number = re.search(r'name="expected_event_id" value="(\d+)"', body)[1]
    assert number == str(event_id(item)) != str(typed["expected_event_id"])
    again = client.post(delivery_url(item), {**typed, "expected_event_id": number})
    assert again.status_code == 200 and again.context["work"]["preview"]


def test_why_a_delivery_was_not_recorded_stands_on_its_own_form(client, buyer, plan, operator):
    """A script draws only the form again, and the reason stood above it, where nobody saw it."""
    _, item = delivered(buyer, plan, operator)
    claim(item, operator)
    client.force_login(operator)
    typed = {**form_data(item, "confirm"), "actual_cost": "999999999999"}
    page = client.post(delivery_url(item), typed)
    part = page.content.decode().split('data-part="delivery"', 1)[1].split("<form", 1)[0]
    assert page.status_code == 400 and 'role="alert"' in part
    assert "قیمت تأمین محصول جدید را درست وارد کنید." in part


def test_the_price_of_a_product_is_only_for_who_may_see_the_products(client, buyer, plan, operator):
    order, _ = paid_order(buyer, operator, [OrderLine(plan, 2)])
    price = panel_toman(order.items.first().price_snapshot)
    client.force_login(staff_with("view_order"))
    assert price not in client.get(order_page(order)).content.decode()
    client.force_login(staff_with("view_order", "view_orderitem"))
    assert price in client.get(order_page(order)).content.decode()
