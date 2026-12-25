"""Money in the shop's account that no payment counts, until it is closed."""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
import time_machine
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.orders.clock import TEHRAN
from apps.orders.models import Order
from apps.orders.report import money
from apps.orders.tests.test_input_clock import operator as operator
from apps.payments.models import Payment, Refund, UnmatchedMoney
from apps.payments.selectors import reconciliation
from apps.payments.services import (
    drop_unmatched_money,
    list_unmatched_money,
    record_manual_payment,
    return_unmatched_money,
    undo_payment,
    use_unmatched_money,
)
from apps.payments.tests.test_payment_undo import place
from apps.payments.tests.test_refund_execution import execute
from apps.payments.tests.test_returned_transfer import back, owe

pytestmark = pytest.mark.django_db(transaction=True)


def listed(actor, amount=10_000, bank_ref="TR-1", arrived_on=None, **facts):
    return list_unmatched_money(
        actor=actor,
        amount=Decimal(amount),
        bank_ref=bank_ref,
        arrived_on=arrived_on or timezone.localdate(),
        **facts,
    )


def paid(order, actor, bank_ref="TR-1"):
    return record_manual_payment(
        order_id=order.pk, actor=actor, amount=order.total_amount, bank_ref=bank_ref
    )


def use(row, actor, order):
    return use_unmatched_money(money_id=row.pk, actor=actor, order_id=order.pk)


def give_back(row, actor, returned_on=None, **changes):
    facts = {
        "destination_kind": "card",
        "destination_last4": "۶۰۳۷",
        "bank_ref": "OUT-۱",
        **changes,
    }
    return return_unmatched_money(
        money_id=row.pk, actor=actor, returned_on=returned_on or timezone.localdate(), **facts
    )


def drop(row, actor, reason="این پول اصلاً نرسیده بود."):
    return drop_unmatched_money(money_id=row.pk, actor=actor, reason=reason)


@pytest.fixture
def clerk():
    """May record payments, and is not the owner."""
    user = User.objects.create_user("clerk@example.test", is_staff=True)
    names = ["add_payment", "change_order", "change_orderitem"]
    user.user_permissions.set(Permission.objects.filter(codename__in=names))
    return User.objects.get(pk=user.pk)


def test_it_is_owed_until_it_is_closed(buyer, plan, operator, clerk):
    order = place(buyer, plan)
    rows = [listed(clerk, 10_000 + n, order_id=order.pk, note=" اضافه‌ی واریز ") for n in range(3)]
    row = UnmatchedMoney.objects.get(pk=rows[0].pk)
    assert (row.status, row.order, row.note) == ("open", order, "اضافه‌ی واریز")
    assert (row.created_by, row.closed_by, row.bank_ref) == (clerk, None, "TR-1")
    orders = Order.objects.all()
    assert money(None, orders)["unmatched"] == {"total": 30_003, "count": 3}
    assert money(None, orders)["debt"] == 30_003
    paid(order, clerk)
    give_back(rows[0], clerk)
    drop(rows[1], operator)
    use(rows[2], clerk, order)
    assert money(None, orders)["debt"] == 0
    row.refresh_from_db()
    assert (row.status, row.destination_last4, row.return_ref) == ("returned", "6037", "OUT-1")
    assert (row.closed_by, row.returned_on) == (clerk, timezone.localdate())
    for closed in rows:
        for again in (
            lambda row: give_back(row, operator),
            lambda row: drop(row, operator),
            lambda row: use(row, operator, order),
        ):
            with pytest.raises(ValidationError, match="قبلاً مشخص شده"):
                again(closed)


def test_whoever_records_payments_may_use_it_but_only_the_owner_calls_it_a_mistake(
    buyer, plan, operator, clerk
):
    order = place(buyer, plan)
    paid(order, operator)
    row = listed(clerk)
    with pytest.raises(PermissionDenied):
        drop(row, clerk)
    clerk.user_permissions.remove(Permission.objects.get(codename="add_payment"))
    for refused in (
        lambda actor: listed(actor, bank_ref="TR-2"),
        lambda actor: use(row, actor, order),
        lambda actor: give_back(row, actor),
        lambda actor: drop(row, actor),
    ):
        for actor in (clerk, buyer):
            with pytest.raises(PermissionDenied):
                refused(actor)
    assert UnmatchedMoney.objects.get().status == "open"


def test_one_transfer_for_two_orders_of_one_price_is_settled_as_the_refusal_says(
    buyer, plan, operator
):
    """The first order's payment counts its own half already, so only the other half is listed."""
    first = place(buyer, plan)
    paid(first, operator)
    second = place(buyer, plan)
    paid(second, operator)
    total = int(first.total_amount)
    whole = listed(operator, 2 * total)
    with pytest.raises(ValidationError, match="فقط ۲۰۰,۰۰۰ تومان"):
        use(whole, operator, first)
    drop(whole, operator)
    use(listed(operator, total), operator, second)
    assert reconciliation(timezone.localdate())["bank_in"] == 2 * total


def test_the_same_line_of_the_bank_is_listed_once(operator):
    row = listed(operator, bank_ref="TR-۱")
    with pytest.raises(ValidationError, match="همین پول قبلاً"):
        listed(operator)
    listed(operator, 20_000)  # another part of the same transfer
    drop(row, operator)
    listed(operator)  # entered again, rightly this time
    assert UnmatchedMoney.objects.filter(status="open").count() == 2


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"amount": 0}, "amount"),
        ({"amount": "0.5"}, "amount"),
        ({"bank_ref": " "}, None),
        ({"arrived_on": date(2090, 1, 1)}, "arrived_on"),
        ({"note": "کارت ۶۰۳۷-۹۹۷۵ ۱۲۳۴ ۵۶۷۰"}, "note"),
        ({"note": "a" * 2001}, "note"),
    ],
)
def test_a_wrong_fact_is_refused(operator, changes, code):
    with pytest.raises(ValidationError) as refusal:
        listed(operator, **changes)
    assert refusal.value.code == code
    assert not UnmatchedMoney.objects.exists()


def test_it_goes_back_between_its_arrival_and_today(operator):
    today = timezone.localdate()
    row = listed(operator, arrived_on=today - timedelta(days=2))
    for day in (today - timedelta(days=3), today + timedelta(days=1)):
        with pytest.raises(ValidationError) as refusal:
            give_back(row, operator, day)
        assert refusal.value.code == "returned_on"
    for wrong in ({"destination_last4": "6037997512345678"}, {"bank_ref": ""}):
        with pytest.raises(ValidationError):
            give_back(row, operator, **wrong)
    give_back(row, operator, today - timedelta(days=2))


def test_only_money_that_its_payment_counts_is_used_for_an_order(buyer, plan, operator):
    order = place(buyer, plan)
    total = int(order.total_amount)
    row = listed(operator, total)
    with pytest.raises(ValidationError, match="هنوز ثبت نشده است"):
        use(row, operator, order)
    payment = paid(order, operator)
    more = listed(operator, total + 1)
    with pytest.raises(ValidationError, match="بیشتر است"):
        use(more, operator, order)
    use(row, operator, order)
    # The payment is full now: one more toman was not in it.
    with pytest.raises(ValidationError, match="بیشتر است"):
        use(listed(operator, 1), operator, order)
    payment = Payment.objects.get(pk=payment.pk)
    assert payment.unmatched_money.get() == row
    with time_machine.travel(timezone.now() + timedelta(days=1), tick=False):
        second = place(buyer, plan)
        paid(second, operator)
    with time_machine.travel(timezone.now() + timedelta(days=2), tick=False):
        # Paid twice: what came after the payment was recorded is not that payment.
        later = listed(operator, total, "TR-2")
        with pytest.raises(ValidationError, match="بعد از ثبت پرداخت"):
            use(later, operator, second)


def test_two_transfers_may_make_one_payment(buyer, plan, operator):
    order = place(buyer, plan)
    first = listed(operator, 1, "TR-1")
    second = listed(operator, int(order.total_amount) - 1, "TR-2")
    paid(order, operator, "TR-2")
    use(first, operator, order)
    use(second, operator, order)
    today = reconciliation(timezone.localdate())
    assert (today["arrived_total"], today["used_total"]) == (order.total_amount,) * 2
    assert today["bank_in"] == order.total_amount


def test_it_is_open_again_once_its_payment_is_undone(buyer, plan, operator):
    order = place(buyer, plan)
    row = listed(operator, int(order.total_amount))
    payment = paid(order, operator)
    use(row, operator, order)
    undo_payment(payment_id=payment.pk, actor=operator, reason="برای سفارش دیگری بود")
    row.refresh_from_db()
    assert (row.status, row.payment, row.closed_by, row.closed_at) == ("open", None, None, None)
    assert reconciliation(timezone.localdate())["bank_in"] == row.amount
    paid(order, operator)
    use(row, operator, order)
    assert money(None, Order.objects.all())["debt"] == 0


# The daily check and the report.


def test_one_story_of_every_correction_agrees_with_the_bank_day_by_day(buyer, plan, operator):
    days = [date(2026, 11, 9) + timedelta(days=n) for n in range(6)]
    # The bank's own list: what came in and what went out.
    bank = {day: [0, 0] for day in days}

    def on(day, hour):
        moment = datetime(day.year, day.month, day.day, hour, tzinfo=TEHRAN)
        return time_machine.travel(moment, tick=False)

    with on(days[0], 9):
        # Paid 10,000 more than the order costs, in one transfer.
        first, refunds = owe(buyer, plan, operator, 2)
        total = int(first.total_amount)
        extra = listed(operator, 10_000, "PAID", order_id=first.pk)
        bank[days[0]][0] += total + 10_000
        # A payment on the wrong order: no such money ever came.
        wrong = place(buyer, plan)
        payment = paid(wrong, operator, "WRONG")
        # A stranger's money.
        stranger = listed(operator, 70_000, "STRANGER")
        bank[days[0]][0] += 70_000
        # Money whose order nobody knows yet, and a slip.
        unknown = listed(operator, int(wrong.total_amount), "UNKNOWN")
        bank[days[0]][0] += int(wrong.total_amount)
        slip = listed(operator, 999, "SLIP")
    with on(days[1], 9):
        undo_payment(payment_id=payment.pk, actor=operator, reason="برای سفارش دیگری بود")
        drop(slip, operator)
        execute(first, refunds, operator, bank_ref="BACK-1")
        bank[days[1]][1] += total
    with on(days[3], 9):
        # Entered a day after the bank returned it.
        back(refunds[0], operator, days[2])
        bank[days[2]][0] += total
        give_back(stranger, operator)
        bank[days[3]][1] += 70_000
        # Now it is known whose the money was. The row is closed only two days later.
        paid(wrong, operator, "UNKNOWN")
    with on(days[4], 9):
        execute(first, refunds, operator, bank_ref="BACK-2")
        give_back(extra, operator)
        bank[days[4]][1] += total + 10_000
    # The payment counts money that came on the first day, so its own day is even only once the
    # row says so.
    assert reconciliation(days[3])["bank_in"] == wrong.total_amount
    with on(days[5], 9):
        use(unknown, operator, wrong)
        orders = Order.objects.all()
        since = [money(datetime(d.year, d.month, d.day, tzinfo=TEHRAN), orders) for d in days]
        ever = money(None, orders)
    for day in days:
        shown = reconciliation(day)
        assert [shown["bank_in"], shown["bank_out"]] == bank[day], day
        assert shown["repeated"] == [] and shown["open_total"] == 0
    left = [sum(bank[day][0] - bank[day][1] for day in days[n:]) for n in range(len(days))]
    assert [figures["net"] for figures in since] == left
    # What the shop has earned, and nothing else.
    assert ever["net"] == left[0] == wrong.total_amount
    assert ever["debt"] == 0 and not Refund.objects.filter(status="owed").exists()


def test_open_money_is_on_every_days_page_and_a_mistake_on_none(operator):
    days = [timezone.localdate() - timedelta(days=n) for n in range(3)]
    row, wrong = listed(operator, arrived_on=days[1]), listed(operator, 20_000)
    drop(wrong, operator)
    assert [[one["money"].pk for one in reconciliation(day)["unmatched"]] for day in days] == [
        [row.pk]
    ] * 3
    assert [reconciliation(day)["arrived_total"] for day in days] == [0, 10_000, 0]
    give_back(row, operator)
    assert [len(reconciliation(day)["unmatched"]) for day in days] == [1, 1, 0]


# The database's own refusals, written past the services.


def refused(action):
    with pytest.raises(IntegrityError), transaction.atomic():
        action()


def test_the_database_keeps_what_was_recorded(buyer, plan, operator):
    order = place(buyer, plan)
    row = listed(operator, note="از مشتری پرسیدیم")
    rows = UnmatchedMoney.objects.filter(pk=row.pk)
    facts = [
        {"amount": 1},
        {"bank_ref": "TR-2"},
        {"arrived_on": date(2026, 1, 1)},
        {"order": order},
        {"note": ""},
        {"created_by": buyer},
        {"created_at": timezone.now()},
    ]
    for state in ("open", "closed"):
        for change in facts:
            refused(lambda change=change: rows.update(**change))
        refused(rows.delete)
        if state == "open":
            give_back(row, operator)


def test_the_database_closes_a_row_once_and_whole(buyer, plan, operator):
    order = place(buyer, plan)
    payment = paid(order, operator)
    row = listed(operator)
    rows = UnmatchedMoney.objects.filter(pk=row.pk)
    who = {"closed_by": operator, "closed_at": timezone.now()}
    given = {
        "status": "returned",
        "returned_on": row.arrived_on,
        "destination_kind": "card",
        "destination_last4": "6037",
        "return_ref": "OUT-1",
        **who,
    }
    for change in (
        {"status": "used", **who},
        {"status": "mistake", **who},
        {"status": "used", "payment": payment},
        {**given, "return_ref": ""},
        {**given, "destination_last4": "60"},
        {**given, "returned_on": row.arrived_on - timedelta(days=1)},
        {**given, "payment": payment},
        {"status": "gone"},
    ):
        refused(lambda change=change: rows.update(**change))
    assert rows.update(status="used", payment=payment, **who) == 1
    again = {"status": "open", "payment": None, "closed_by": None, "closed_at": None}
    refused(lambda: rows.update(**again))
    refused(lambda: rows.update(status="mistake", payment=None, reason="x"))


CARD = "6037997512345670"


@pytest.mark.parametrize(
    "written",
    [
        CARD,
        "6037 9975 1234 5670",
        "6037.9975.1234.5670",
        "6037–9975–1234–5670",
        "6037_9975_1234_5670",
        "6037\u200c9975\u200c1234\u200c5670",
        "\u20666037\u2069 9975 1234 5670",
        "۶۰۳۷ - ۹۹۷۵ - ۱۲۳۴ - ۵۶۷۰",
        "IR06 2960 0000 0010 0324 2000 01",
        "062960000000100324200001",
    ],
)
def test_a_whole_card_or_sheba_number_stays_out_of_every_note(buyer, plan, operator, written):
    note = f"کارت {written} علی"
    with pytest.raises(ValidationError, match="چهار رقم آخر کافی است"):
        listed(operator, note=note)
    payment = paid(place(buyer, plan), operator)
    with pytest.raises(ValidationError, match="چهار رقم آخر کافی است"):
        undo_payment(payment_id=payment.pk, actor=operator, reason=note)
    payment.refresh_from_db()
    assert payment.status == "verified"


@pytest.mark.parametrize(
    "note",
    [
        "پیگیری ۱۲۳۴۵۶۷۸۹۰۱۲ ۱۴۰۵",
        "سفارش‌های 1045 1046 1047 1048",
        "09121234567 09127654321",
        "کارت 5670",
    ],
)
def test_other_numbers_in_a_note_are_taken(operator, note):
    assert listed(operator, note=note).note == note
