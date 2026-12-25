"""Undoing a payment that was recorded on the wrong order."""

import json
from datetime import timedelta

import pytest
import time_machine
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.forms.models import model_to_dict
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Plan
from apps.core.formatting import format_jalali, to_persian_digits
from apps.notifications import services as notifications
from apps.notifications.models import Notification
from apps.orders import holiday
from apps.orders import services as orders
from apps.orders.models import DiscountCode, DiscountRedemption, Order, OrderItem
from apps.orders.report import money
from apps.orders.selectors import customer_orders, customer_summary, customer_timeline
from apps.orders.tests.test_delivery import deliver
from apps.orders.tests.test_input_clock import act, event_id
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel
from apps.payments.models import Payment, Refund
from apps.payments.selectors import reconciliation, reference_matches
from apps.payments.services import record_manual_payment, undo_payment

pytestmark = pytest.mark.django_db(transaction=True)

REASON = "پول مال سفارش دیگری بود."


def place(buyer, plan, *, quantity=1, code="", **changes):
    plan = Plan.objects.get(pk=plan.pk)
    for name, value in changes.items():
        setattr(plan, name, value)
    plan.save()
    typed = "target@example.test" if plan.input_type == "email" else None
    return orders.place_order(
        user=buyer, lines=[orders.OrderLine(plan, quantity, typed)], discount_code=code
    )


def pay(order, operator, bank_ref="TR-1"):
    return record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref=bank_ref
    )


def undo(payment, operator, reason=REASON):
    return undo_payment(payment_id=payment.pk, actor=operator, reason=reason)


def facts(order):
    """Every stored fact of an order's items that a payment could have left a mark on."""
    rows = order.items.order_by("pk").defer("customer_input")
    return [model_to_dict(row, exclude=["customer_input"]) | _hidden(row) for row in rows]


def _hidden(item):
    fields = [field.name for field in OrderItem._meta.fields if not field.editable]
    return {name: getattr(item, name) for name in fields}


def moves(item):
    return list(item.events.order_by("pk").values_list("from_status", "to_status", "actor"))


@pytest.mark.parametrize("telegram, kind", [(False, "none"), (True, "none"), (False, "email")])
def test_the_items_are_again_exactly_what_they_were_before_the_payment(
    buyer, plan, operator, telegram, kind
):
    order = place(
        buyer, plan, telegram_required=telegram, input_type=kind, stock_quantity=3, max_quantity=1
    )
    before = facts(order)
    payment = pay(order, operator)
    item = order.items.get()
    if telegram:
        act(orders.receive_input, item, operator)
    else:
        act(orders.request_input, item, operator)
    # A stopped clock, a sent warning and the day it named are marks of the payment too.
    OrderItem.objects.filter(pk=item.pk).update(
        input_notice=OrderItem.InputNotice.FINAL, input_cancel_on=timezone.localdate()
    )
    assert facts(order) != before
    undo(payment, operator)
    assert facts(order) == before
    assert Plan.objects.get(pk=plan.pk).stock_quantity == 2  # still kept for this customer


def test_an_undone_payment_keeps_who_when_and_why(buyer, plan, operator):
    clerk = User.objects.create_superuser("clerk@example.test")
    order = place(buyer, plan)
    payment = pay(order, clerk)
    began = timezone.now()
    undo(payment, operator, f"  {REASON}  ")
    row = Payment.objects.get()
    assert (row.status, row.amount, row.bank_ref) == ("undone", payment.amount, "TR-1")
    assert (row.matched_by, row.verified_at) == (clerk, payment.verified_at)
    assert (row.undone_by, row.undo_reason) == (operator, REASON)
    assert began <= row.undone_at <= timezone.now()
    last = order.items.get().events.latest("pk")
    assert (last.from_status, last.to_status, last.actor) == (
        "QUEUED",
        "PENDING_PAYMENT",
        "operator",
    )
    assert (last.actor_user, last.note) == (operator, REASON)


@pytest.mark.parametrize("age", [timedelta(minutes=5), timedelta(hours=30)])
def test_the_customer_has_a_whole_day_to_pay_and_the_minutes_check_leaves_the_order(
    buyer, plan, operator, age
):
    with time_machine.travel(timezone.now() - age, tick=False):
        order = place(buyer, plan)
        payment = pay(order, operator)
    undo(payment, operator)
    order.refresh_from_db()
    left = order.unpaid_expires_at - timezone.now()
    assert timedelta(hours=23, minutes=59) < left <= timedelta(hours=24)
    assert orders.expire_unpaid_orders() == 0
    assert order.items.get().status == "PENDING_PAYMENT"
    [summary] = [customer_summary(row) for row in customer_orders(buyer)]
    assert summary["lead"]["state"] == "unpaid" and summary["can_cancel"]
    assert summary["money"]["paid"] is None


@pytest.mark.parametrize("telegram", [False, True])
def test_the_real_payment_works_afterwards(buyer, plan, operator, telegram):
    order = place(buyer, plan, telegram_required=telegram, max_quantity=1)
    undo(pay(order, operator), operator)
    paid = pay(order, operator, "TR-2")
    item = order.items.get()
    assert item.status == ("AWAITING_INPUT" if telegram else "QUEUED")
    assert item.paid_at == paid.verified_at
    if telegram:
        act(orders.receive_input, item, operator)
    deliver(order.items.get(), operator)
    assert set(Payment.objects.values_list("bank_ref", "status")) == {
        ("TR-1", "undone"),
        ("TR-2", "verified"),
    }


@pytest.mark.parametrize("closed_by", ["expired_unpaid", "customer_before_payment"])
def test_an_order_the_payment_had_opened_again_is_closed_again(buyer, plan, operator, closed_by):
    DiscountCode.objects.create(code="SAVE", kind="fixed", value=1000, max_uses=1)
    order = place(buyer, plan, quantity=2, code="SAVE", stock_quantity=5)
    closing = timezone.now() + timedelta(hours=25)
    with time_machine.travel(closing, tick=False):
        if closed_by == "expired_unpaid":
            orders.expire_unpaid_orders()
        else:
            Order.objects.filter(pk=order.pk).update(unpaid_expires_at=closing + timedelta(hours=1))
            orders.cancel_unpaid_order(order_id=order.pk, actor=buyer)
    order.refresh_from_db()
    deadline, before = order.unpaid_expires_at, facts(order)
    # Twice, so that a second mistake finds the first one's rows in the history and is not misled.
    for day in (2, 3):
        with time_machine.travel(closing + timedelta(days=day), tick=False):
            payment = pay(order, operator, f"TR-{day}")
            assert Plan.objects.get(pk=plan.pk).stock_quantity == 3
            undo(payment, operator)
        assert facts(order) == before
        order.refresh_from_db()
        assert order.cancelled_at == closing and order.unpaid_expires_at == deadline
        assert Plan.objects.get(pk=plan.pk).stock_quantity == 5
        assert DiscountCode.objects.get().used_count == 0
        assert DiscountRedemption.objects.get().released_at is not None
    assert {item.cancel_reason for item in order.items.all()} == {closed_by}
    item = order.items.first()
    assert moves(item)[-2:] == [
        ("QUEUED", "PENDING_PAYMENT", "operator"),
        ("PENDING_PAYMENT", "CANCELLED", "system"),
    ]
    # The money that was really sent for it is still taken.
    assert orders.can_pay_order(order)


def test_an_order_closed_again_keeps_no_details_longer_than_it_would_have(buyer, plan, operator):
    order = place(buyer, plan, input_type="email", max_quantity=1)
    closing = timezone.now() + timedelta(hours=25)
    with time_machine.travel(closing, tick=False):
        orders.expire_unpaid_orders()
    with time_machine.travel(closing + timedelta(days=20), tick=False):
        undo(pay(order, operator), operator)
    day = timezone.localdate(closing) + timedelta(days=orders.RETENTION_DAYS)
    assert orders.delete_expired_details(day - timedelta(days=1)) == 0
    assert orders.delete_expired_details(day) == 1
    assert order.items.get().customer_input == ""


def test_only_the_owner_may_undo(buyer, plan, operator):
    payment = pay(place(buyer, plan), operator)
    helper = User.objects.create_user("helper@example.test", is_staff=True)
    helper.user_permissions.set(Permission.objects.all())
    gone = User.objects.create_superuser("gone@example.test", is_active=False)
    outside = User.objects.create_user("outside@example.test")
    User.objects.filter(pk=outside.pk).update(is_superuser=True, is_staff=False)
    for actor in (helper, gone, outside, buyer):
        with pytest.raises(PermissionDenied):
            undo(payment, User.objects.get(pk=actor.pk))
    # Asked of the stored account, not of the one the page was opened with.
    User.objects.filter(pk=operator.pk).update(is_superuser=False)
    with pytest.raises(PermissionDenied):
        undo(payment, operator)
    assert Payment.objects.get().status == "verified"


@pytest.mark.parametrize("reason", ["", "   ", "ا" * 2001])
def test_a_reason_is_needed(buyer, plan, operator, reason):
    payment = pay(place(buyer, plan), operator)
    with pytest.raises(ValidationError):
        undo(payment, operator, reason)
    assert Payment.objects.get().status == "verified"


def test_one_delivered_or_cancelled_product_is_enough_to_refuse(buyer, plan, operator):
    delivered = place(buyer, plan, quantity=2)
    first = pay(delivered, operator)
    cancelled = place(buyer, plan, quantity=2)
    second = pay(cancelled, operator, "TR-2")
    deliver(delivered.items.first(), operator)
    cancel(cancelled.items.first(), operator)
    assert Refund.objects.count() == 1
    for payment, word in ((first, "تحویل"), (second, "لغو")):
        items = payment.order.items.order_by("pk")
        before = facts(payment.order)
        with pytest.raises(ValidationError, match=word):
            undo(payment, operator)
        assert facts(payment.order) == before and items.last().status == "QUEUED"
        assert Payment.objects.get(pk=payment.pk).status == "verified"


def test_a_second_press_says_it_is_done_and_changes_nothing(buyer, plan, operator):
    order = place(buyer, plan)
    payment = pay(order, operator)
    undo(payment, operator)
    count = order.items.get().events.count()
    with pytest.raises(ValidationError, match="قبلاً"):
        undo(payment, operator, "دوباره")
    assert order.items.get().events.count() == count
    assert Payment.objects.get().undo_reason == REASON
    # Nor does it touch the payment that came after it.
    again = pay(order, operator, "TR-2")
    with pytest.raises(ValidationError, match="قبلاً"):
        undo(payment, operator, "دوباره")
    assert Payment.objects.get(pk=again.pk).status == "verified"


def test_an_undone_payment_counts_nowhere_and_its_reference_is_free(buyer, plan, operator):
    order = place(buyer, plan)
    payment = pay(order, operator)
    other = place(User.objects.create_user("second@example.test"), plan)
    everything = Order.objects.all()
    assert reference_matches("TR-1", other.pk) == {order.pk: order.order_number}
    assert money(None, everything)["received"]["count"] == 1
    undo(payment, operator)
    assert reference_matches("TR-1", other.pk) == {}
    assert money(None, everything)["received"] == {"total": 0, "count": 0}
    day = reconciliation(timezone.localdate(), viewable=set)
    assert day["payments"] == [] and day["payment_total"] == 0
    right = pay(other, operator)
    day = reconciliation(timezone.localdate(), viewable=set)
    assert [row["payment"] for row in day["payments"]] == [right] and not day["repeated"]


def test_a_customer_left_with_two_unpaid_orders_can_pay_or_cancel_either(buyer, plan, operator):
    first = place(buyer, plan)
    payment = pay(first, operator)
    second = place(buyer, plan)
    undo(payment, operator)
    pay(second, operator, "TR-2")
    orders.cancel_unpaid_order(order_id=first.pk, actor=buyer)
    assert first.items.get().status == "CANCELLED" and second.items.get().status == "QUEUED"


def test_a_holiday_leaves_an_undone_order_alone_and_holds_the_later_payment(buyer, plan, operator):
    order = place(buyer, plan)
    payment = pay(order, operator)
    opened = holiday.start(actor=operator, expected_latest=None)
    assert order.items.get().sla_paused_at is not None
    undo(payment, operator)
    assert order.items.get().sla_paused_at is None
    pay(order, operator, "TR-2")
    assert order.items.get().sla_paused_at is not None
    holiday.end(actor=operator, expected_open=opened.pk)
    assert order.items.get().sla_paused_at is None


def test_the_customers_history_says_the_mistake_was_put_right(buyer, plan, operator):
    order = place(buyer, plan)
    undo(pay(order, operator), operator)
    assert [row["status"] for row in customer_timeline(order)] == [
        "سفارش ثبت شد",
        "پرداخت تأیید شد",
        "ثبت اشتباه پرداخت اصلاح شد",
    ]
    assert REASON not in json.dumps(customer_timeline(order), default=str, ensure_ascii=False)


# What the customer is told.


@pytest.fixture
def chat(settings, buyer):
    settings.TELEGRAM_BOT_TOKEN = "123:token"  # noqa: S105
    User.objects.filter(pk=buyer.pk).update(telegram_id=77)


@pytest.fixture
def sent(monkeypatch):
    messages = []
    monkeypatch.setattr(
        "apps.core.telegram.send_message", lambda chat, text, **kwargs: messages.append(text)
    )
    return messages


def told(template="payment_undone"):
    return {row.channel: row for row in Notification.objects.filter(template_name=template)}


def test_the_customer_gets_one_short_message_with_the_new_deadline(buyer, plan, operator, chat):
    order = place(buyer, plan)
    undo(pay(order, operator), operator)
    order.refresh_from_db()
    rows = told()
    assert set(rows) == {"email", "telegram"} and rows["email"].status == "held"
    until = timezone.localtime(order.unpaid_expires_at)
    clock = to_persian_digits(until.strftime("%H:%M"))
    for text in (rows["email"].text_body, rows["email"].html_body, rows["telegram"].text_body):
        assert "اشتباهی" in text and format_jalali(until) in text and clock in text
        assert "@premshop_support" in text and REASON not in text
    assert not Notification.objects.filter(template_name="item_cancelled").exists()


def test_the_customer_of_an_order_closed_again_is_not_asked_to_pay(buyer, plan, operator, chat):
    order = place(buyer, plan)
    Order.objects.filter(pk=order.pk).update(unpaid_expires_at=timezone.now())
    orders.expire_unpaid_orders()
    undo(pay(order, operator), operator)
    assert Notification.objects.filter(template_name="item_cancelled", channel="email").count() == 1
    for row in told().values():
        assert "اشتباهی" in row.text_body and "منتظر پرداخت" not in row.text_body


def test_a_payment_message_still_waiting_does_not_go_out(buyer, plan, operator, chat, sent):
    order = place(buyer, plan, telegram_required=True, max_quantity=1)
    undo(pay(order, operator), operator)
    notifications.send_due_telegram()
    assert len(sent) == 1 and "اشتباهی" in sent[0]
    for template in ("payment_confirmed", "input_requested"):
        rows = told(template)
        assert {row.last_error_class for row in rows.values()} == {"superseded"}, template
    # The next, real payment is news again.
    pay(order, operator, "TR-2")
    notifications.send_due_telegram()
    assert len(sent) == 3


def test_the_message_is_dropped_once_the_order_has_moved_on(buyer, plan, operator, chat, sent):
    order = place(buyer, plan)
    undo(pay(order, operator), operator)
    pay(order, operator, "TR-2")
    notifications.send_due_telegram()
    assert len(sent) == 1 and "تأیید شد" in sent[0]
    assert told()["telegram"].last_error_class == "superseded"


# The database's own refusals, written past the service on purpose.


def refused(action):
    with pytest.raises(IntegrityError), transaction.atomic():
        action()


def write(payment, operator, **changes):
    values = {
        "status": "undone",
        "undone_by": operator,
        "undone_at": timezone.now(),
        "undo_reason": REASON,
        **changes,
    }
    return Payment.objects.filter(pk=payment.pk).update(**values)


def test_the_database_wants_every_fact_of_an_undoing(buyer, plan, operator):
    payment = pay(place(buyer, plan), operator)
    refused(lambda: write(payment, operator, undone_by=None))
    refused(lambda: write(payment, operator, undone_at=None))
    refused(lambda: write(payment, operator, undo_reason=""))
    refused(lambda: write(payment, operator, verified_at=None))
    refused(lambda: write(payment, operator, status="verified"))
    assert write(payment, operator) == 1


@pytest.mark.parametrize(
    "change", [{"amount": 1}, {"bank_ref": "TR-9"}, {"matched_by": None}, {"method": "gateway"}]
)
def test_the_database_keeps_what_was_recorded(buyer, plan, operator, change):
    payment = pay(place(buyer, plan), operator)
    refused(lambda: write(payment, operator, **change))
    refused(lambda: write(payment, operator, verified_at=timezone.now()))
    write(payment, operator)
    refused(lambda: Payment.objects.filter(pk=payment.pk).update(**change))
    refused(lambda: Payment.objects.filter(pk=payment.pk).update(status="verified"))
    refused(lambda: Payment.objects.filter(pk=payment.pk).delete())


def test_the_database_undoes_no_payment_of_an_order_that_has_moved_on(buyer, plan, operator):
    delivered = place(buyer, plan, quantity=2)
    first = pay(delivered, operator)
    cancelled = place(buyer, plan, quantity=2)
    second = pay(cancelled, operator, "TR-2")
    deliver(delivered.items.first(), operator)
    cancel(cancelled.items.first(), operator)
    refused(lambda: write(first, operator))
    refused(lambda: write(second, operator))


def test_a_payment_that_was_never_verified_cannot_be_undone(buyer, plan, operator):
    order = place(buyer, plan)
    draft = Payment.objects.create(
        order=order, method="manual", amount=200000, bank_ref="TR-1", matched_by=operator
    )
    refused(lambda: write(draft, operator, verified_at=timezone.now()))
    with pytest.raises(Payment.DoesNotExist):
        undo(draft, operator)
    assert event_id(order.items.get())
