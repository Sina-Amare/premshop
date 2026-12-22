import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from html import unescape

import pytest
import time_machine

from apps.orders.clock import TEHRAN
from apps.orders.services import OrderLine
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.payments.models import Payment, Refund
from apps.payments.tests.test_refund_execution import execute

pytestmark = pytest.mark.django_db


def test_the_report_uses_tehran_boundaries_and_sums_each_grouped_refund_once(buyer, plan, operator):
    from apps.payments.selectors import reconciliation

    midnight = datetime(2026, 11, 9, tzinfo=TEHRAN)
    with time_machine.travel(midnight - timedelta(minutes=1), tick=False):
        order, items = paid_order(buyer, operator, [OrderLine(plan, 2)])
        for item in items:
            cancel(item, operator)
    refunds = list(Refund.objects.order_by("pk"))
    # Enter tomorrow, with the bank's time of exactly midnight today.
    with time_machine.travel(midnight + timedelta(days=1, hours=1), tick=False):
        execute(order, refunds, operator, executed_at=midnight)
    yesterday = reconciliation(date(2026, 11, 8))
    today = reconciliation(date(2026, 11, 9))
    tomorrow = reconciliation(date(2026, 11, 10))
    assert (yesterday["payment_total"], yesterday["owed_total"], yesterday["sent_total"]) == (
        400000,
        400000,
        0,
    )
    assert (today["payment_total"], today["owed_total"], today["sent_total"]) == (0, 0, 400000)
    assert len(today["refunds"]) == 2
    assert all(not row["owed_today"] and row["sent_today"] for row in today["refunds"])
    assert not tomorrow["payments"] and not tomorrow["refunds"]
    assert sum(row["refund"].amount for row in today["refunds"]) == today["sent_total"]


def test_a_refund_owed_and_sent_on_the_day_appears_once_with_two_flags(buyer, plan, operator):
    from apps.payments.selectors import reconciliation

    with time_machine.travel(datetime(2026, 11, 9, 0, 1, tzinfo=TEHRAN), tick=False):
        order, items = paid_order(buyer, operator, [OrderLine(plan, 1)])
        cancel(items[0], operator)
        execute(order, [Refund.objects.get()], operator)
    report = reconciliation(date(2026, 11, 9))
    assert len(report["payments"]) == len(report["refunds"]) == 1
    assert report["refunds"][0]["owed_today"] and report["refunds"][0]["sent_today"]
    assert (report["payment_total"], report["owed_total"], report["sent_total"]) == (
        200000,
        200000,
        200000,
    )


def test_reference_matches_cross_record_types_and_days_but_exclude_the_same_order(
    buyer, plan, operator
):
    from apps.payments.selectors import reconciliation, reference_matches

    earlier = datetime(2026, 11, 7, 12, tzinfo=TEHRAN)
    with time_machine.travel(earlier, tick=False):
        first, _ = paid_order(buyer, operator, [OrderLine(plan, 1)])
        Payment.objects.filter(order=first).update(bank_ref="TR- ۱۲\t٣")
    with time_machine.travel(earlier + timedelta(days=1), tick=False):
        second, items = paid_order(buyer, operator, [OrderLine(plan, 2)])
        for item in items:
            cancel(item, operator)
        refunds = list(Refund.objects.order_by("pk"))
        execute(second, refunds, operator, bank_ref="TR-123")
    assert reference_matches("TR-۱٢۳", second.pk) == {first.pk: first.order_number}
    assert reference_matches("TR-123", first.pk) == {second.pk: second.order_number}
    report = reconciliation(date(2026, 11, 8))
    assert all(row["duplicates"] == {first.pk: first.order_number} for row in report["refunds"])
    assert reference_matches("not-there", second.pk) == {}
    assert reference_matches("", second.pk) == {}


def test_reference_matching_does_not_remove_punctuation_or_change_case(buyer, plan, operator):
    from apps.payments.selectors import reference_matches

    order, _ = paid_order(buyer, operator, [OrderLine(plan, 1)])
    Payment.objects.filter(order=order).update(bank_ref="Ref-0012")
    assert reference_matches("Ref-۰۰۱۲", -1) == {order.pk: order.order_number}
    assert reference_matches("ref-0012", -1) == {}
    assert reference_matches("Ref0012", -1) == {}


def test_only_verified_payments_and_executed_refunds_have_bank_activity(buyer, plan, operator):
    from apps.payments.selectors import reconciliation, reference_matches

    order, items = paid_order(buyer, operator, [OrderLine(plan, 1)])
    cancel(items[0], operator)
    Payment.objects.create(order=order, method="gateway", amount=Decimal(1), bank_ref="pending-ref")
    report = reconciliation(order.created_at.astimezone(TEHRAN).date())
    assert len(report["payments"]) == 1
    assert report["owed_total"] == 200000 and report["sent_total"] == 0
    assert reference_matches("pending-ref", -1) == {}


def test_the_payment_pages_name_a_staff_member_who_has_only_a_number(client, buyer, plan):
    from django.urls import reverse

    from apps.accounts.models import User
    from apps.core.formatting import to_latin_digits

    staff = User.objects.create_superuser(phone="09125550001")
    order, _ = paid_order(buyer, staff, [OrderLine(plan, 1)])
    # Another viewer, so the panel's header does not show the recorder's number.
    client.force_login(User.objects.create_superuser("viewer@example.test"))

    for url in (
        reverse("admin:orders_order_change", args=[order.pk]),
        reverse("admin:orders_order_reconciliation"),
    ):
        # Whichever digits the page writes a number in.
        assert "09125550001" in to_latin_digits(client.get(url).content.decode()), url


@pytest.mark.parametrize("name", ["report", "reconciliation"])
def test_the_bank_matching_day_lights_the_report_it_is_reached_from(rf, operator, name):
    from django.contrib import admin
    from django.urls import reverse

    request = rf.get(reverse(f"admin:orders_order_{name}"))
    request.user = operator
    lit = [
        str(item["title"])
        for group in admin.site.get_sidebar_list(request)  # type: ignore[attr-defined]
        for item in group["items"]
        if item["active"]
    ]
    assert lit == ["گزارش سفارش‌ها"]


def test_a_repeated_bank_reference_is_named_once_with_every_order_it_belongs_to(
    client, buyer, plan, operator
):
    """One reference on several orders used to print the same long warning in every row."""
    from django.urls import reverse

    from apps.payments.selectors import reconciliation

    orders = [paid_order(buyer, operator, [OrderLine(plan, 1)])[0] for _ in range(3)]
    Payment.objects.update(bank_ref="BANK-77")
    [repeated] = reconciliation(datetime.now(TEHRAN).date())["repeated"]
    assert repeated["reference"] == "BANK-77"
    assert repeated["orders"] == {order.pk: order.order_number for order in orders}

    client.force_login(operator)
    body = client.get(reverse("admin:orders_order_reconciliation")).content.decode()
    assert body.count("تراکنش آن را در حساب بانکی بررسی کنید.") == 1
    warning = body.split('class="order-reference-warning"', 1)[1].split("</ul>", 1)[0]
    for order in orders:
        assert reverse("admin:orders_order_change", args=[order.pk]) in warning
    # Each payment still shows that its own number is one of them.
    assert body.count(">تکراری</span>") == 3
    Payment.objects.filter(order=orders[0]).update(bank_ref="BANK-78")
    Payment.objects.filter(order=orders[1]).update(bank_ref="BANK-79")
    assert (
        "order-reference-warning"
        not in client.get(reverse("admin:orders_order_reconciliation")).content.decode()
    )


@pytest.mark.parametrize(
    ("name", "query", "place"),
    [
        ("payments_payment_changelist", "?q=BANK-77&status__exact=verified", "پرداخت‌ها"),
        ("orders_order_reconciliation", "?day=today", "تطبیق یک روز با حساب بانکی"),
        ("orders_order_report", "?range=today", "گزارش سفارش‌ها"),
    ],
)
def test_an_order_opened_from_a_page_about_money_leads_back_to_it(
    client, buyer, plan, operator, name, query, place
):
    """Every one of these led to the whole list of orders, and the search was gone."""
    from urllib.parse import parse_qs, urlencode, urlsplit

    from django.urls import reverse
    from django.utils.html import escape

    from apps.core.formatting import input_jalali

    orders = [paid_order(buyer, operator, [OrderLine(plan, 1)])[0] for _ in range(2)]
    Payment.objects.update(bank_ref="BANK-77")
    client.force_login(operator)
    if query == "?day=today":
        query = "?" + urlencode({"day": input_jalali(datetime.now(TEHRAN).date())})
    page = reverse(f"admin:{name}") + query
    order_url = reverse("admin:orders_order_change", args=[orders[0].pk])

    body = unescape(client.get(page).content.decode())
    links = re.findall(rf'href="({re.escape(order_url)}[^"]*)"', body)
    assert links, "positive control: the page links to the order"
    assert {parse_qs(urlsplit(link).query)["return_to"][0] for link in links} == {page}

    order_page = client.get(links[0]).content.decode()
    assert f'<a href="{escape(page)}">بازگشت به {place}</a>' in order_page
    plain = client.get(order_url).content.decode()
    assert "بازگشت به فهرست سفارش‌ها</a>" in plain
