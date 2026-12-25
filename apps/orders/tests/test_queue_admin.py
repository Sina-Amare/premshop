from datetime import timedelta
from urllib.parse import parse_qsl

import pytest
import time_machine
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.core.formatting import to_persian_digits
from apps.orders.admin import queue_overview
from apps.orders.models import Order, OrderItem
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.payments.models import Refund
from apps.payments.tests.test_refund_execution import execute

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator(client):
    user = User.objects.create_superuser("queue-operator@example.test")
    client.force_login(user)
    return user


def listing():
    return reverse("admin:orders_order_changelist")


def make_order(buyer, plan, status="QUEUED", **times):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    OrderItem.objects.filter(order=order).update(status=status, **times)
    return order


def test_a_page_past_the_end_stays_on_its_tab(client, operator, buyer, plan, monkeypatch):
    """The last order of a page was delivered, and «p=3» in the address answered with the first
    page of another tab."""
    monkeypatch.setattr(admin.site._registry[Order], "list_per_page", 2)
    now = timezone.now()
    made = [make_order(buyer, plan, "AWAITING_INPUT", input_requested_at=now) for _ in range(3)]

    response = client.get(listing(), {"tab": "waiting", "p": "9"})

    assert response.status_code == 200
    changelist = response.context["cl"]
    assert response.context["queue_tab"] == "waiting"
    assert changelist.page_num == 2 and len(changelist.result_list) == 1
    assert set(changelist.result_list) <= set(made)


def test_tabs_counts_urgency_search_and_mixed_orders(client, operator, buyer, plan):
    now = timezone.now()
    later = make_order(buyer, plan, due_at=now + timedelta(hours=5))
    overdue = make_order(buyer, plan, due_at=now - timedelta(hours=1))
    waiting = make_order(buyer, plan, "AWAITING_INPUT", input_requested_at=now)
    item = waiting.items.get()
    item.pk = None
    item.status, item.due_at = "QUEUED", now + timedelta(hours=2)
    item.save()
    unpaid = make_order(buyer, plan, "PENDING_PAYMENT")
    response = client.get(listing())
    assert list(response.context["cl"].result_list) == [overdue, waiting, later]
    assert response.context["queue_counts"] == {
        "unpaid": 1,
        "queued": 3,
        "waiting": 1,
        "claims": 0,
        "renewals": 0,
        "refunds": 0,
    }
    for tab, expected in [("unpaid", [unpaid]), ("waiting", [waiting])]:
        response = client.get(listing(), {"tab": tab})
        assert list(response.context["cl"].result_list) == expected
    for term in [str(overdue.order_number), to_persian_digits(overdue.order_number)]:
        response = client.get(listing(), {"q": term})
        assert list(response.context["cl"].result_list) == [overdue]
        assert response.context["queue_counts"] == {
            "unpaid": 0,
            "queued": 1,
            "waiting": 0,
            "claims": 0,
            "renewals": 0,
            "refunds": 0,
        }
    # A search looks through every order, whatever tab it starts from.
    response = client.get(listing(), {"q": buyer.email.upper()})
    assert len(response.context["cl"].result_list) == 4
    assert client.get(listing(), {"q": "missing@example.test"}).context["cl"].result_count == 0
    assert client.get(listing(), {"tab": "all"}).context["cl"].result_count == 4


def test_the_refunds_tab_lists_what_is_owed_oldest_first_to_whoever_may_see_refunds(
    client, operator, buyer, plan
):
    plan.input_type, plan.telegram_required = "none", False
    plan.save()
    first, (first_item,) = paid_order(buyer, operator, [OrderLine(plan, 1)])
    second, (second_item,) = paid_order(buyer, operator, [OrderLine(plan, 1)])
    third, (third_item,) = paid_order(buyer, operator, [OrderLine(plan, 1)])
    # Refunds owed middle, first, last: neither order number's direction gives this order.
    cancel(second_item, operator)
    cancel(first_item, operator)
    cancel(third_item, operator)
    settled, (settled_item,) = paid_order(buyer, operator, [OrderLine(plan, 1)])
    cancel(settled_item, operator)
    execute(settled, list(Refund.objects.filter(order_item=settled_item)), operator)
    paid_order(buyer, operator, [OrderLine(plan, 1)])
    response = client.get(listing(), {"tab": "refunds"})
    assert response.context["queue_tab"] == "refunds"
    assert list(response.context["cl"].result_list) == [second, first, third]
    assert response.context["queue_counts"]["refunds"] == 3
    assert "refunds" in [tab["name"] for tab in response.context["queue_tabs"]]
    home = {tile["url"]: tile["count"] for tile in queue_overview(operator)}
    assert home[f"{listing()}?tab=refunds"] == 3

    # Hiding the tab is not enough: the request itself is refused the refunds.
    staff = User.objects.create_user("orders-only@example.test", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_order"))
    client.force_login(staff)
    response = client.get(listing(), {"tab": "refunds"})
    assert response.context["queue_tab"] == "queued"
    assert "refunds" not in response.context["queue_counts"]
    assert "refunds" not in [tab["name"] for tab in response.context["queue_tabs"]]
    assert f"{listing()}?tab=refunds" not in [tile["url"] for tile in queue_overview(staff)]


def test_waits_freeze_the_clock_without_inventing_a_deadline(client, operator, buyer, plan):
    now = timezone.now().replace(microsecond=0)
    first = make_order(buyer, plan, "AWAITING_INPUT", input_requested_at=now)
    paused = make_order(
        buyer,
        plan,
        "AWAITING_INPUT",
        input_requested_at=now - timedelta(days=1),
        sla_paused_at=now - timedelta(days=1),
        due_at=now - timedelta(days=1) + timedelta(hours=2),
    )
    with time_machine.travel(now, tick=False):
        body = client.get(listing(), {"tab": "waiting"}).content.decode()
        assert ">همین حالا</span>" in body
        assert "مهلت تحویل متوقف است، ۲ ساعت مانده" in body
        assert 'data-clock="overdue"' not in body
    with time_machine.travel(now + timedelta(days=2), tick=False):
        body = client.get(listing(), {"tab": "waiting"}).content.decode()
        # Two days on, the stopped clock still reads what was left when it stopped.
        assert "متوقف است، ۲ ساعت مانده" in body and 'data-clock="overdue"' not in body
        detail = client.get(reverse("admin:orders_order_change", args=[paused.pk]))
        assert "متوقف است، ۲ ساعت مانده" in detail.content.decode()
    assert first.items.get().due_at is None
    assert paused.items.get().due_at == now - timedelta(days=1) + timedelta(hours=2)


@pytest.mark.parametrize("tab", ["unpaid", "queued", "waiting", "claims", "all"])
def test_queue_is_private_and_refuses_before_order_queries(client, buyer, plan, tab):
    order = make_order(buyer, plan)
    # Short order numbers can also occur inside SVG path coordinates.
    order.order_number = 9876543210123456
    order.save(update_fields=["order_number"])
    for user in [None, buyer, User.objects.create_user("unpermitted@example.test", is_staff=True)]:
        client.logout()
        if user:
            client.force_login(user)
        with CaptureQueriesContext(connection) as queries:
            response = client.get(listing(), {"tab": tab})
        assert response.status_code == (403 if user and user.is_staff else 302)
        assert not any('"orders_' in query["sql"] for query in queries)
        for marker in (str(order.order_number), to_persian_digits(order.order_number)):
            assert marker not in response.content.decode()
        assert "queue_counts" not in (response.context or {})
        if response.status_code == 302:
            assert (
                "private" in response["Cache-Control"] and "no-store" in response["Cache-Control"]
            )
    staff = User.objects.create_user("view-orders@example.test", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_order"))
    client.force_login(staff)
    response = client.get(listing(), {"tab": tab})
    assert response.status_code == 200
    assert "private" in response["Cache-Control"] and "no-store" in response["Cache-Control"]


@pytest.mark.parametrize(
    "tab,status",
    [
        ("unpaid", "PENDING_PAYMENT"),
        ("queued", "QUEUED"),
        ("waiting", "AWAITING_INPUT"),
        ("all", "QUEUED"),
    ],
)
@pytest.mark.parametrize("search", [False, True])
def test_five_and_fifteen_orders_cost_the_same_queries(
    client, operator, buyer, plan, queries_for, tab, status, search
):
    def add(start, stop):
        for index in range(start, stop):
            customer = User.objects.create_user(f"queue-{index}@example.test")
            order = make_order(customer, plan, status, due_at=timezone.now())
            source = order.items.get()
            for _ in range(2):
                source.pk = None
                source.save()

    params = {"tab": tab, **({"q": "@example.test"} if search else {})}
    add(0, 5)
    few, response = queries_for(listing(), params)
    assert len(response.context["cl"].result_list) == 5
    add(5, 15)
    many, response = queries_for(listing(), params)
    assert len(response.context["cl"].result_list) == 15
    assert response.context["queue_counts"]["queued" if tab == "all" else tab] == 15
    assert few == many


def test_a_tab_pressed_during_a_search_shows_what_it_counts(client, operator, buyer, plan):
    """A search looks everywhere, so its tabs are the way to narrow it: each counted what the
    search found there, and pressing it changed nothing."""
    queued, waiting = (make_order(buyer, plan, status) for status in ("QUEUED", "AWAITING_INPUT"))
    make_order(User.objects.create_user("other@example.test"), plan)
    response = client.get(listing(), {"tab": "waiting", "q": buyer.email})
    assert response.context["queue_tab"] == "all"
    assert {*response.context["cl"].result_list} == {queued, waiting}
    tabs = {tab["name"]: tab for tab in response.context["queue_tabs"]}
    assert tabs["queued"]["count"] == 1
    narrowed = client.get(listing() + tabs["queued"]["url"])
    assert narrowed.context["queue_tab"] == "queued"
    assert [*narrowed.context["cl"].result_list] == [queued]
    tabs = {tab["name"]: tab for tab in narrowed.context["queue_tabs"]}
    assert tabs["waiting"]["count"] == 1
    everywhere = client.get(listing() + tabs["all"]["url"])
    assert everywhere.context["queue_tab"] == "all"
    assert everywhere.context["cl"].result_count == 2
    # The form keeps the tab of the last words. New ones are not lost in it.
    kept = dict(parse_qsl(tabs["queued"]["url"].removeprefix("?")))
    anew = client.get(listing(), {**kept, "q": str(waiting.order_number)})
    assert anew.context["queue_tab"] == "all"
    assert [*anew.context["cl"].result_list] == [waiting]


def test_a_typed_order_number_leads_the_results(client, operator, buyer, plan):
    """The digits of 1002 are also in phone numbers and bank references, and such orders stood
    before the order itself."""
    now = timezone.now()
    order = make_order(buyer, plan, due_at=now + timedelta(hours=5))
    number = str(order.order_number)
    namesake = User.objects.create_user(f"buyer{number}@example.test")
    newer = make_order(namesake, plan, due_at=now + timedelta(hours=1))

    def found(**query):
        return list(client.get(listing(), query).context["cl"].result_list)

    for tab in ("queued", "all"):
        assert found(tab=tab, q=number) == [order, newer], tab
        assert found(tab=tab, q=f"سفارش {to_persian_digits(number)}")[0] == order, tab
    # A column that was asked for keeps its own order.
    assert found(tab="all", q=number, o="-1") == [newer, order]


@pytest.mark.usefixtures("many_orders")
def test_pagination_preserves_search_and_tab(client, operator, buyer, plan):
    for _ in range(26):
        make_order(buyer, plan)
    response = client.get(listing(), {"q": buyer.email, "tab": "queued"})
    assert len(response.context["cl"].result_list) == 25
    response = client.get(listing(), {"q": buyer.email, "tab": "queued", "p": 2})
    assert len(response.context["cl"].result_list) == 1
    assert response.context["queue_counts"]["queued"] == 26
    assert 'aria-label="صفحه‌های سفارش‌ها"' in response.content.decode()
    assert ">۲</span>" in response.content.decode()


def test_deadline_boundaries_and_missing_deadlines(client, operator, buyer, plan):
    now = timezone.now().replace(microsecond=0)
    with time_machine.travel(now, tick=False):
        make_order(buyer, plan, due_at=now)
        missing = make_order(buyer, plan)
        response = client.get(listing())
        body = response.content.decode()
        assert 'data-clock="overdue"' in body and "کمتر از یک دقیقه از مهلت گذشته" in body
        assert "مهلت ثبت نشده است" in body
        assert list(response.context["cl"].result_list)[-1] == missing
        paused = make_order(
            buyer,
            plan,
            "AWAITING_INPUT",
            input_requested_at=now,
            sla_paused_at=now,
            due_at=now - timedelta(hours=1),
        )
        body = client.get(listing(), {"tab": "waiting"}).content.decode()
        assert "مهلت تحویل متوقف است، ۱ ساعت از مهلت گذشته" in body
        assert 'data-clock="paused"' in body and 'data-clock="overdue"' not in body
        assert paused.items.get().due_at == now - timedelta(hours=1)


def test_unpaid_and_waiting_sort_oldest_first(client, operator, buyer, plan):
    now = timezone.now()
    newer = make_order(buyer, plan, "AWAITING_INPUT", input_requested_at=now)
    older = make_order(buyer, plan, "AWAITING_INPUT", input_requested_at=now - timedelta(days=7))
    assert list(client.get(listing(), {"tab": "waiting"}).context["cl"].result_list) == [
        older,
        newer,
    ]
    OrderItem.objects.filter(order__in=[newer, older]).update(status="PENDING_PAYMENT")
    Order.objects.filter(pk=newer.pk).update(unpaid_expires_at=now + timedelta(hours=1))
    Order.objects.filter(pk=older.pk).update(unpaid_expires_at=now - timedelta(hours=1))
    assert list(client.get(listing(), {"tab": "unpaid"}).context["cl"].result_list) == [
        older,
        newer,
    ]


def test_lists_never_select_or_render_customer_input(client, operator, buyer, plan, settings):
    order = make_order(buyer, plan)
    item = order.items.get()
    item.customer_input = "private-delivery-target@example.test"
    item.save(update_fields=["customer_input"])
    settings.FIELD_ENCRYPTION_KEY = ""
    for tab in ["queued", "waiting", "unpaid", "all"]:
        with CaptureQueriesContext(connection) as queries:
            response = client.get(listing(), {"tab": tab})
        assert response.status_code == 200
        assert "private-delivery-target" not in response.content.decode()
        assert not any('"customer_input"' in query["sql"] for query in queries)


@pytest.mark.usefixtures("many_orders")
def test_second_page_five_and_fifteen_rows_cost_the_same_queries(
    client, operator, buyer, plan, queries_for
):
    for _ in range(30):
        make_order(buyer, plan)
    params = {"tab": "queued", "q": buyer.email, "p": 2}
    few, response = queries_for(listing(), params)
    assert len(response.context["cl"].result_list) == 5
    for _ in range(10):
        make_order(buyer, plan)
    many, response = queries_for(listing(), params)
    assert len(response.context["cl"].result_list) == 15
    assert many == few


@pytest.mark.parametrize("field", ["tracking_token", "submission_digest", "checkout_id"])
def test_the_list_never_answers_a_question_about_a_secret_address(
    client, operator, buyer, plan, field
):
    """A prefix that matched or did not would give away, character by character, the address
    that opens a customer's order without a password."""
    order = make_order(buyer, plan)
    asked = {f"{field}__startswith": str(getattr(order, field))[:3]}
    assert client.get(listing(), asked).status_code == 400
    assert client.get(listing(), {"tab": "all", "q": str(order.order_number)}).status_code == 200


@pytest.mark.parametrize("field", ["placement_email", "placement_phone"])
def test_the_list_never_answers_a_question_about_a_contact_this_account_may_not_see(
    client, buyer, plan, field
):
    """The page and its search keep a customer's contacts from an account that may not see
    customers; a prefix in the address read them out letter by letter."""
    order = make_order(buyer, plan)
    Order.objects.filter(pk=order.pk).update(
        placement_email="placed@example.test", placement_phone="09121110001"
    )
    order.refresh_from_db()
    known = getattr(order, field)
    helper = User.objects.create_user("helper@example.test", is_staff=True)
    helper.user_permissions.set(
        Permission.objects.filter(codename__in=["view_order", "view_orderitem"])
    )
    client.force_login(helper)
    for lookup, value in ((field, known), (f"{field}__startswith", known[:3])):
        assert client.get(listing(), {"tab": "all", lookup: value}).status_code == 400
    number = {"tab": "all", "q": str(order.order_number)}
    assert list(client.get(listing(), number).context["cl"].result_list) == [order]

    helper.user_permissions.add(Permission.objects.get(codename="view_user"))
    found = client.get(listing(), {"tab": "all", f"{field}__startswith": known[:3]})
    assert list(found.context["cl"].result_list) == [order]
