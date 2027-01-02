"""The panel's list of money that is no order's payment, and what says that some is open."""

import html
import re
from datetime import timedelta
from urllib.parse import quote

import pytest
import time_machine
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.core.formatting import input_jalali, to_panel_digits
from apps.orders.services import cancel_unpaid_order
from apps.orders.tests.test_delivery import deliver, queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation_admin import signed_in
from apps.payments.models import UnmatchedMoney
from apps.payments.selectors import reconciliation
from apps.payments.tests.test_payment_undo import place
from apps.payments.tests.test_refund_execution import execute
from apps.payments.tests.test_returned_transfer import owe
from apps.payments.tests.test_unmatched_money import clerk as clerk
from apps.payments.tests.test_unmatched_money import drop, give_back, listed, paid, use

pytestmark = pytest.mark.django_db(transaction=True)

LIST = reverse("admin:orders_order_unmatched")
HOME = reverse("admin:index")
DAILY = reverse("admin:orders_order_reconciliation")
REPORT = reverse("admin:orders_order_report")


def closing(row, way=""):
    url = reverse("admin:orders_order_close_unmatched", args=[row.pk])
    return f"{url}?as={way}" if way else url


def words(answer):
    return html.unescape(re.sub(r"\s+", " ", answer.content.decode()))


def told(answer):
    return re.findall(r'name="told" value="([^"]+)"', words(answer))


def facts(**changes):
    today = input_jalali(timezone.localdate())
    return {"amount": "۱۰,۰۰۰", "bank_ref": "TR-1", "arrived_on": today, **changes}


def test_money_is_listed_then_seen_until_it_is_closed(buyer, plan, clerk, operator):
    order = place(buyer, plan)
    paid(order, clerk)
    client, owner = signed_in(clerk), signed_in(operator)
    number = to_panel_digits(order.order_number)
    assert 'data-job="unmatched"' not in words(client.get(HOME)) + words(owner.get(REPORT))
    # The extra of the order's own transfer: the same reference, and no question about it.
    answer = client.post(LIST, facts(order=number, note="اضافه‌ی واریز"), follow=True)
    assert answer.redirect_chain and "پول در فهرست ثبت شد." in words(answer)
    row = UnmatchedMoney.objects.get()
    assert (row.amount, row.order, row.created_by) == (10_000, order, clerk)
    for page in (
        words(answer),
        words(owner.get(DAILY)),
        words(owner.get(f"{DAILY}?day=1404/01/01")),
    ):
        assert "۱۰,۰۰۰ تومان" in page and "اضافه‌ی واریز" in page and closing(row) in page
    for page in (words(client.get(HOME)), words(owner.get(REPORT))):
        [line] = re.findall(r'<a class="work-line"[^>]*data-job="unmatched">.*?</a>', page)
        assert f'href="{LIST}"' in line and "جمعاً ۱۰,۰۰۰ تومان" in line
    assert "بدهی تا امروز، ۰ بازپرداخت و ۱ پول بلاتکلیف" in words(owner.get(REPORT))
    page = words(owner.get(reverse("admin:orders_order_change", args=[order.pk])))
    assert "پول جدا از پرداخت" in page and closing(row) in page
    day = input_jalali(timezone.localdate())
    given = {"returned_on": day, "bank_ref": "OUT-1", "destination_kind": "card"}
    answer = client.post(closing(row, "returned"), {**given, "destination_last4": "۶۰۳۷"})
    assert answer.status_code == 302 and answer["Location"] == LIST
    row.refresh_from_db()
    assert (row.status, row.closed_by, row.return_ref) == ("returned", clerk, "OUT-1")
    assert 'data-job="unmatched"' not in words(client.get(HOME)) + words(owner.get(REPORT))
    page = words(owner.get(DAILY))
    assert "پول‌های بلاتکلیف برگردانده‌شده" in page and closing(row) not in page
    assert "OUT-1" in words(client.get(LIST))


def test_only_whoever_records_payments_may_open_it(buyer, clerk, operator, client):
    row = listed(clerk)
    staff = signed_in(clerk)
    assert "ثبت اشتباه بود" not in words(staff.get(closing(row)))
    assert staff.get(closing(row, "mistake")).status_code == 403
    assert staff.post(closing(row, "mistake"), {"note": "اشتباه"}).status_code == 403
    clerk.user_permissions.remove(Permission.objects.get(codename="add_payment"))
    for url in (LIST, closing(row)):
        assert staff.get(url).status_code == staff.post(url).status_code == 403
        assert client.get(url).status_code == 302  # to the sign-in
    assert 'data-job="unmatched"' not in words(staff.get(HOME))
    owner = signed_in(operator)
    assert owner.post(closing(row, "mistake"), {"note": " "}).status_code == 400
    assert owner.post(closing(row, "mistake"), {"note": "نرسیده بود"}).status_code == 302
    assert UnmatchedMoney.objects.get().status == "mistake"
    assert owner.get(closing(row, "gone")).status_code == owner.get(f"{LIST}99/").status_code == 404


@pytest.mark.parametrize(
    ("box", "typed"),
    [
        ("amount", ""),
        ("amount", "0"),
        ("bank_ref", ""),
        ("arrived_on", "1405/13/01"),
        ("arrived_on", "future"),
        ("order", "999999"),
        ("order", "99999999999999999999999"),
        ("order", "abc"),
        ("note", "6037997512345670"),
    ],
)
def test_a_wrong_fact_is_said_in_its_box_and_nothing_typed_is_lost(clerk, box, typed):
    if typed == "future":
        typed = input_jalali(timezone.localdate() + timedelta(days=1))
    answer = signed_in(clerk).post(LIST, facts(**{"note": "نمی‌دانیم", box: typed}))
    assert answer.status_code == 400
    [wrong] = re.findall(r'<(?:input|textarea)[^>]*aria-invalid="true"[^>]*>', words(answer))
    assert f'id="id_{box}"' in wrong
    assert box == "note" or "نمی‌دانیم" in words(answer)
    assert not UnmatchedMoney.objects.exists()


def test_a_reference_seen_before_is_asked_about_once(buyer, plan, clerk):
    order = place(buyer, plan)
    paid(order, clerk)
    client = signed_in(clerk)
    answer = client.post(LIST, facts())
    assert answer.status_code == 400 and "شماره‌ی آن سفارش را هم بنویسید" in words(answer)
    assert client.post(LIST, facts(told=told(answer))).status_code == 302
    # The same line again is refused; another amount of the same transfer is only asked about.
    assert "همین پول قبلاً" in words(client.post(LIST, facts(told=told(answer))))
    answer = client.post(LIST, facts(amount="5000", order=order.order_number))
    assert "برای ۱۰,۰۰۰ تومان هم ثبت شده" in words(answer) and len(told(answer)) == 1
    assert (
        client.post(
            LIST, facts(amount="5000", order=order.order_number, told=told(answer))
        ).status_code
        == 302
    )
    assert UnmatchedMoney.objects.count() == 2


def test_money_used_for_an_order_is_compared_with_its_payment(buyer, plan, clerk):
    order = place(buyer, plan)
    known, extra = listed(clerk, int(order.total_amount)), listed(clerk, 5_000)
    client = signed_in(clerk)
    data = {"order": to_panel_digits(order.order_number)}
    answer = client.post(closing(known, "used"), data)
    assert answer.status_code == 400 and "هنوز ثبت نشده است" in words(answer)
    paid(order, clerk)
    # Not what was paid: said once, since it may be owed back.
    answer = client.post(closing(extra, "used"), data)
    assert answer.status_code == 400 and "باید آن را برگردانید" in words(answer)
    assert UnmatchedMoney.objects.filter(status="open").count() == 2
    # The very payment asks nothing.
    assert client.post(closing(known, "used"), data).status_code == 302
    # Told once, a press may still be refused: the payment has no room left.
    answer = client.post(closing(extra, "used"), {**data, "told": told(answer)})
    assert answer.status_code == 400 and "بیشتر است" in words(answer)
    assert "تکلیف این پول قبلاً مشخص شده است" in words(client.get(closing(known)))


def test_recording_a_payment_points_to_the_same_money_on_the_list(buyer, plan, clerk):
    order = place(buyer, plan)
    row = listed(clerk, int(order.total_amount))
    client = signed_in(clerk)
    record = reverse("admin:orders_order_record_manual_payment", args=[order.pk])
    data = {"amount": str(order.total_amount), "bank_ref": "TR-۱"}
    page = words(client.post(record, data, follow=True))
    assert f"{closing(row, 'used')}&order={order.order_number}" in page
    use(row, clerk, order)
    # A paid order takes no second payment: the page leads to the list instead.
    page = words(client.get(record, follow=True))
    assert "پول‌های بلاتکلیف ثبت کنید" in page
    [to_list] = re.findall(rf'href="({LIST}\?order={order.order_number}[^"]*)"', page)
    change = reverse("admin:orders_order_change", args=[order.pk])
    page = words(client.get(to_list))
    assert f'<a href="{change}">بازگشت به سفارش</a>' in page
    assert f'value="{order.order_number}"' in page


def test_money_used_for_the_payment_is_not_called_apart_from_it(buyer, plan, operator):
    first, other = place(buyer, plan), listed(operator, 5_000)
    paid(first, operator)
    use(other, operator, first)
    second = place(buyer, plan)
    paid(second, operator, "TR-2")
    use(listed(operator, 6_000, order_id=first.pk), operator, second)
    client = signed_in(operator)
    page = words(client.get(reverse("admin:orders_order_change", args=[first.pk])))
    assert re.findall(r"<dt>([^<]*) <span[^>]*>(استفاده‌شده [^<]*)</span></dt><dd>(\S+)", page) == [
        ("حساب‌شده در همین پرداخت", "استفاده‌شده برای سفارش", "۵,۰۰۰"),
        ("پول جدا از پرداخت", "استفاده‌شده برای سفارش دیگر", "۶,۰۰۰"),
    ]


def test_a_total_that_comes_in_two_transfers_is_recorded_as_the_form_says(buyer, plan, clerk):
    order = place(buyer, plan)
    total = int(order.total_amount)
    client, number = signed_in(clerk), to_panel_digits(order.order_number)
    record = reverse("admin:orders_order_record_manual_payment", args=[order.pk])
    answer = client.post(record, {"amount": str(total - 50_000), "bank_ref": "TR-1"})
    assert answer.status_code == 400 and "اگر کمتر رسیده است" in words(answer)
    first = {"amount": str(total - 50_000), "order": number}
    assert client.post(LIST, facts(**first)).status_code == 302
    with time_machine.travel(timezone.now() + timedelta(days=1), tick=False):
        client = signed_in(clerk)
        whole = {"amount": str(total), "bank_ref": "TR-2"}
        assert client.post(record, whole).status_code == 302
        use_it = closing(UnmatchedMoney.objects.get(), "used")
        asked = client.post(use_it, {"order": number})
        done = client.post(use_it, {"order": number, "told": told(asked)})
        assert (asked.status_code, done.status_code) == (400, 302)
        days = [timezone.localdate() - timedelta(days=n) for n in (1, 0)]
        assert [reconciliation(day)["bank_in"] for day in days] == [total - 50_000, 50_000]


@pytest.mark.parametrize("state", ["cancelled", "delivered", "refunded"])
def test_an_order_with_open_money_does_not_say_that_nothing_is_owed(
    buyer, plan, operator, clerk, state
):
    if state == "cancelled":
        order = place(buyer, plan)
        cancel_unpaid_order(order_id=order.pk, actor=operator, note="منصرف شد")
    elif state == "refunded":
        order, refunds = owe(buyer, plan, operator)
        execute(order, refunds, operator)
    else:
        order, item = queued(buyer, plan, operator)
        deliver(item, operator)
    change = reverse("admin:orders_order_change", args=[order.pk])
    support = User.objects.create_user("support@example.test", is_staff=True)
    support.user_permissions.set(Permission.objects.filter(codename="view_order"))
    owner = signed_in(operator)

    def first(client):
        return words(client.get(change)).split('class="order-now"')[1].split("</section>")[0]

    nothing = re.compile("بدهکار نیستید|کاری نمانده است")
    assert nothing.search(first(owner)) and "بلاتکلیف" not in first(owner)
    rows = [listed(clerk, amount, order_id=order.pk) for amount in (10_000, 5_000)]
    for client in (owner, signed_in(clerk)):
        card = first(client)
        assert "۱۵,۰۰۰ تومان برای این سفارش به حساب رسیده" in card and not nothing.search(card)
        assert f'href="{closing(rows[0])}?return_to={quote(change, safe="")}"' in card
    # Whoever may not settle it hears that it is there, without the amount.
    card = first(signed_in(support))
    assert "پولی به حساب رسیده که باید تکلیفش مشخص شود" in card and not nothing.search(card)
    assert "۱۵,۰۰۰" not in card and closing(rows[0]) not in card
    for row in rows:
        give_back(row, clerk)
    assert nothing.search(first(owner))


def test_a_reference_of_money_that_came_in_is_asked_about_when_money_goes_out(
    buyer, plan, operator, clerk
):
    """The number beside the form is the customer's, and the receipt of the transfer has another."""
    asked = "این شماره‌ی پیگیری پولی است که به حساب فروشگاه رسیده"
    paid(place(buyer, plan), operator, "PAID")
    rows = [listed(clerk, 10_000 + n, f"TR-{n}") for n in range(3)]
    client = signed_in(clerk)
    day = input_jalali(timezone.localdate())
    given = {"returned_on": day, "destination_kind": "card", "destination_last4": "6037"}
    for row, typed in zip(rows, ("TR-۰", "PAID", "OUT-1"), strict=True):
        answer = client.post(closing(row, "returned"), {**given, "bank_ref": typed})
        if typed != "OUT-1":
            assert answer.status_code == 400 and asked in words(answer)
            assert len(told(answer)) == 1
            data = {**given, "bank_ref": typed, "told": told(answer)}
            answer = client.post(closing(row, "returned"), data)
        assert answer.status_code == 302
    assert UnmatchedMoney.objects.filter(status="returned").count() == 3


def test_the_extra_of_the_same_transfer_brings_no_warning(buyer, plan, clerk):
    order = place(buyer, plan)
    extra = listed(clerk, order_id=order.pk)  # typed before the payment itself
    client = signed_in(clerk)
    record = reverse("admin:orders_order_record_manual_payment", args=[order.pk])
    answer = client.post(
        record, {"amount": str(order.total_amount), "bank_ref": "TR-1"}, follow=True
    )
    assert "پرداخت ثبت شد." in words(answer) and "همین شماره‌ی پیگیری" not in words(answer)
    extra.refresh_from_db()
    assert extra.status == "open"


def test_the_list_says_what_became_of_each_and_leads_back(buyer, plan, clerk, operator):
    order = place(buyer, plan)
    paid(order, operator)
    rows = [listed(clerk, amount) for amount in (10_000, 20_000, int(order.total_amount), 40_000)]
    give_back(rows[0], clerk)
    drop(rows[1], operator, "دو بار ثبت شده بود")
    use(rows[2], clerk, order)
    page = words(signed_in(operator).get(f"{LIST}?return_to={DAILY}"))
    open_part, closed_part = page.split('id="unmatched-closed-title"')
    assert "۴۰,۰۰۰ تومان" in open_part and "۱ مورد" in open_part and f'href="{DAILY}"' in open_part
    assert "دو بار ثبت شده بود" in closed_part and "OUT-1" in closed_part
    assert f"سفارش {to_panel_digits(order.order_number)}" in closed_part
    assert closing(rows[3]) in open_part and "تعیین تکلیف</a>" not in closed_part


def test_an_order_the_staff_may_not_see_is_not_named(buyer, plan, clerk, monkeypatch):
    from apps.payments.admin import PaymentOrderAdmin

    order = place(buyer, plan)
    listed(clerk, order_id=order.pk)
    monkeypatch.setattr(PaymentOrderAdmin, "viewable_orders", lambda self, request, pks: set())
    client = signed_in(clerk)
    number = to_panel_digits(order.order_number)
    assert f"سفارش {number}" not in words(client.get(LIST))
    answer = client.post(LIST, facts(bank_ref="TR-2", order=order.order_number))
    assert answer.status_code == 400 and "سفارشی با این شماره پیدا نکردیم" in words(answer)


def test_a_payment_with_money_that_was_sent_back_is_asked_about_before_it_is_recorded(
    buyer, plan, clerk, operator
):
    order = place(buyer, plan)
    drop(listed(clerk, bank_ref="TR-2"), operator)
    give_back(listed(clerk, order.total_amount), clerk)
    client = signed_in(clerk)
    record = reverse("admin:orders_order_record_manual_payment", args=[order.pk])
    data = {"amount": str(order.total_amount), "bank_ref": "TR-۱"}
    answer = client.post(record, data)
    assert answer.status_code == 400 and "به فرستنده‌اش برگردانده شده است" in words(answer)
    assert not order.payments.exists()
    assert client.post(record, {**data, "told": told(answer)}).status_code == 302
    # A row entered by mistake says nothing about its reference, and neither does what came
    # beyond this order's own total and was sent back.
    other = place(buyer, plan)
    give_back(listed(clerk, bank_ref="TR-2", order_id=other.pk), clerk)
    record = reverse("admin:orders_order_record_manual_payment", args=[other.pk])
    data = {"amount": str(other.total_amount), "bank_ref": "TR-2"}
    assert client.post(record, data).status_code == 302


def test_a_colleague_who_may_not_see_payments_is_asked_without_their_facts(
    buyer, plan, clerk, operator
):
    order = place(buyer, plan)
    paid(order, operator, "SECRET-7")
    row = listed(operator, 990, "OTHER-1")
    clerk.user_permissions.add(Permission.objects.get(codename="view_orderitem"))
    asked = facts(order=to_panel_digits(order.order_number))
    seen = words(signed_in(clerk).post(closing(row, "used"), asked))
    assert "پرداخت این سفارش با مبلغ یا شماره‌ی پیگیری دیگری ثبت شده است" in seen
    assert "SECRET-7" not in seen
    assert "SECRET-7" in words(signed_in(operator).post(closing(row, "used"), asked))
    row.refresh_from_db()
    assert row.status == "open"
