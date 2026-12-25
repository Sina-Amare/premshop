"""A refund whose transfer the bank sent back."""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
import time_machine
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.tests.test_telegram_link import framed
from apps.notifications import services as notifications
from apps.notifications.models import Notification
from apps.orders import services as orders
from apps.orders.clock import TEHRAN
from apps.orders.models import Order, OrderItem
from apps.orders.report import money
from apps.orders.selectors import customer_summary, customer_timeline, order_for_tracking
from apps.orders.services import OrderLine
from apps.orders.tests.test_input_clock import event_id, pay
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.payments.models import Refund, ReturnedTransfer
from apps.payments.selectors import reconciliation, reference_matches
from apps.payments.services import return_transfer
from apps.payments.tests.test_payment_undo import chat as chat
from apps.payments.tests.test_payment_undo import sent as sent
from apps.payments.tests.test_payment_undo import told
from apps.payments.tests.test_refund_execution import execute

pytestmark = pytest.mark.django_db(transaction=True)

DAY = date(2026, 11, 9)


def at(day, hour=12):
    return datetime(day.year, day.month, day.day, hour, tzinfo=TEHRAN)


def owe(buyer, plan, operator, count=1):
    order, items = paid_order(buyer, operator, [OrderLine(plan, count)])
    for item in items:
        cancel(item, operator)
    return order, list(Refund.objects.filter(order_item__order=order).order_by("pk"))


def back(refund, actor, returned_on=None, **changes):
    return return_transfer(
        refund_id=refund.pk,
        actor=actor,
        returned_on=returned_on or timezone.localdate(),
        expected_event_id=changes.pop("seen", None) or event_id(refund.order_item),
    )


def test_the_money_is_owed_again_and_the_first_transfer_stays(buyer, plan, operator):
    clerk = User.objects.create_superuser("clerk@example.test")
    order, [refund] = owe(buyer, plan, operator)
    sent_at = timezone.now()
    execute(order, [refund], clerk, bank_ref="TR-1", executed_at=sent_at)
    back(refund, operator)
    refund.refresh_from_db()
    assert (refund.status, refund.amount, refund.bank_ref, refund.executed_at) == (
        "owed",
        200000,
        "",
        None,
    )
    item = order.items.get()
    assert (item.status, item.cancel_reason) == ("CANCELLED", "supply_failure")
    last = item.events.latest("pk")
    assert (last.from_status, last.to_status, last.actor_user) == (
        "REFUNDED",
        "CANCELLED",
        operator,
    )
    first = ReturnedTransfer.objects.get()
    assert (first.refund, first.amount, first.bank_ref) == (refund, 200000, "TR-1")
    assert (first.destination_kind, first.destination_last4) == ("card", "6037")
    assert (first.executed_by, first.executed_at) == (clerk, sent_at)
    assert (first.returned_on, first.created_by) == (timezone.localdate(), operator)
    # Sent again to the right card, it is paid back like any other; and can come back once more.
    execute(order, [refund], clerk, bank_ref="TR-2", destination_last4="1111")
    assert order.items.get().status == "REFUNDED"
    back(refund, operator)
    execute(order, [refund], clerk, bank_ref="TR-3")
    assert list(ReturnedTransfer.objects.values_list("bank_ref", flat=True)) == ["TR-1", "TR-2"]
    assert Refund.objects.get().bank_ref == "TR-3"


def test_all_that_one_transfer_carried_comes_back_together(buyer, plan, operator, chat):
    order, refunds = owe(buyer, plan, operator, 3)
    execute(order, refunds[:1], operator, bank_ref="TR-1")
    execute(order, refunds[1:], operator, bank_ref="TR-2")
    # Any product of the transfer leads to all of it.
    returned = back(refunds[2], operator)
    assert [row.pk for row in returned] == [refunds[1].pk, refunds[2].pk]
    assert [row.status for row in Refund.objects.order_by("pk")] == ["executed", "owed", "owed"]
    assert list(order.items.order_by("pk").values_list("status", flat=True)) == [
        "REFUNDED",
        "CANCELLED",
        "CANCELLED",
    ]
    rows = told("refund_returned")
    assert set(rows) == {"email", "telegram"} and rows["email"].status == "held"
    framed(rows["telegram"].text_body)
    for text in (rows["email"].text_body, rows["email"].html_body, rows["telegram"].text_body):
        assert "۴۰۰,۰۰۰ تومان" in text and "بانک آن را به ما برگرداند" in text
        assert "@premshop_support" in text and "به نام خودتان" in text
        assert "TR-2" not in text and "6037" not in text and "۶۰۳۷" not in text


def test_an_amount_that_went_out_in_two_records_of_one_transfer_comes_back_whole(
    buyer, plan, operator
):
    order, refunds = owe(buyer, plan, operator, 2)
    execute(order, refunds[:1], operator, bank_ref="TR-12")
    execute(order, refunds[1:], operator, bank_ref="TR- ۱۲")  # and some seconds later
    assert len(back(refunds[0], operator)) == 2


def test_only_the_owner_may_record_it(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator)
    helper = User.objects.create_user("helper@example.test", is_staff=True)
    helper.user_permissions.set(Permission.objects.all())
    for actor in (helper, buyer):
        with pytest.raises(PermissionDenied):
            back(refund, User.objects.get(pk=actor.pk))
    assert Refund.objects.get().status == "executed"


def test_a_second_press_or_a_page_of_the_first_transfer_changes_nothing(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator, bank_ref="TR-1")
    page = event_id(refund.order_item)
    back(refund, operator, seen=page)
    with pytest.raises(ValidationError, match="قبلاً ثبت شده"):
        back(refund, operator, seen=page)
    execute(order, [refund], operator, bank_ref="TR-2")
    with pytest.raises(ValidationError, match="دوباره باز کنید"):
        back(refund, operator, seen=page)
    assert Refund.objects.get().bank_ref == "TR-2" and ReturnedTransfer.objects.count() == 1


def test_the_money_comes_back_between_its_transfer_and_today(buyer, plan, operator):
    with time_machine.travel(at(DAY, 9), tick=False):
        order, [refund] = owe(buyer, plan, operator)
    with time_machine.travel(at(DAY), tick=False):
        execute(order, [refund], operator)
    with time_machine.travel(at(DAY + timedelta(days=2)), tick=False):
        for wrong in (DAY - timedelta(days=1), DAY + timedelta(days=3)):
            with pytest.raises(ValidationError) as refused:
                back(refund, operator, wrong)
            assert refused.value.code == "returned_on"
        back(refund, operator, DAY)
    assert ReturnedTransfer.objects.get().returned_on == DAY


def test_no_detail_is_kept_longer_for_it(buyer, plan, operator):
    plan.input_type, plan.max_quantity = "email", 1
    plan.save()
    cancelled_on = at(DAY)
    with time_machine.travel(cancelled_on, tick=False):
        order = orders.place_order(user=buyer, lines=[OrderLine(plan, 1, "target@example.test")])
        pay(order, operator)
        cancel(order.items.get(), operator)
        refund = Refund.objects.get()
        execute(order, [refund], operator)
    with time_machine.travel(cancelled_on + timedelta(days=20), tick=False):
        back(refund, operator)
    due = DAY + timedelta(days=orders.RETENTION_DAYS)
    assert orders.delete_expired_details(due - timedelta(days=1)) == 0
    assert orders.delete_expired_details(due) == 1


# What the customer reads.


def test_the_customers_pages_say_what_happened_and_ask_for_the_number_again(
    buyer, plan, operator, client
):
    order, [refund] = owe(buyer, plan, operator)
    client.force_login(buyer)
    page = f"/account/orders/{order.order_number}/"
    assert "بانک واریز قبلی" not in client.get(page).content.decode()
    execute(order, [refund], operator)
    back(refund, operator)
    body = client.get(page).content.decode()
    assert "بانک واریز قبلی را به ما برگرداند." in body and "شماره‌ی کارت یا شبا" in body
    history = [row["status"] for row in customer_timeline(order)]
    assert history[-2:] == ["بازگشت وجه انجام شد", "بانک پول را به ما برگرداند"]
    tracked = order_for_tracking(order.tracking_token)[0]
    assert tracked["timeline"][-1]["status"] == "بانک پول را به ما برگرداند"
    assert customer_summary(order)["card"]["state"] == "refund_owed"
    execute(order, [refund], operator, bank_ref="TR-2")
    assert "بانک واریز قبلی" not in client.get(page).content.decode()


def test_a_word_that_the_money_was_sent_does_not_go_out_after_it_came_back(
    buyer, plan, operator, chat, sent
):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator)
    back(refund, operator)
    notifications.send_due_telegram()
    notifications.send_due_notifications()
    assert {row.last_error_class for row in told("item_refunded").values()} == {"superseded"}
    assert "برگرداند" in sent[-1] and not any("به حسابتان برگرداندیم" in text for text in sent)
    # The next transfer is news again.
    execute(order, [refund], operator, bank_ref="TR-2")
    notifications.send_due_telegram()
    assert "واریز شد" in sent[-1]


def test_the_word_of_the_return_is_dropped_once_the_money_went_out_again(
    buyer, plan, operator, chat, sent
):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator)
    back(refund, operator)
    execute(order, [refund], operator, bank_ref="TR-2")
    notifications.send_due_telegram()
    assert {row.last_error_class for row in told("refund_returned").values()} == {"superseded"}
    assert Notification.objects.filter(template_name="item_refunded", status="sent").count() == 1


def test_the_word_of_the_return_still_goes_out_after_retention_deleted_the_details(
    buyer, plan, operator, chat, sent
):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator)
    back(refund, operator)
    item = order.items.get()
    item.events.create(from_status="CANCELLED", to_status="CANCELLED", actor="system")
    notifications.send_due_telegram()
    assert told("refund_returned")["telegram"].status == "sent"


# The daily check and the report.


def test_each_day_has_what_the_bank_shows_for_it(buyer, plan, operator):
    days = [DAY + timedelta(days=n) for n in range(4)]
    with time_machine.travel(at(days[0], 9), tick=False):
        order, refunds = owe(buyer, plan, operator, 2)
    total = sum((row.amount for row in refunds), Decimal(0))
    with time_machine.travel(at(days[0]), tick=False):
        execute(order, refunds, operator, bank_ref="TR-1")
    with time_machine.travel(at(days[3], 9), tick=False):
        back(refunds[0], operator, days[1])
    with time_machine.travel(at(days[3]), tick=False):
        execute(order, refunds, operator, bank_ref="TR-2", executed_at=at(days[2]))
        everything = money(None, Order.objects.all())
        since = money(at(days[1], 0), Order.objects.all())
    figures = [
        tuple(report[name] for name in ("owed_total", "sent_total", "returned_total"))
        for report in map(reconciliation, days)
    ]
    assert figures == [(total, total, 0), (0, 0, total), (0, total, 0), (0, 0, 0)]
    assert [len(reconciliation(day)["refunds"]) for day in days] == [2, 2, 2, 0]
    first = reconciliation(days[0])["refunds"][0]["transfer"]
    assert (first.bank_ref, first.returned_on) == ("TR-1", days[1])
    assert (everything["sent"], everything["returned"]) == (
        {"total": 2 * total, "count": 4},
        {"total": total, "count": 2},
    )
    assert everything["net"] == 0 and everything["owed"]["total"] == 0
    assert (since["sent"]["total"], since["returned"]["total"]) == (total, total)


def test_its_reference_is_still_known_for_other_orders_but_not_for_its_own(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator, bank_ref="TR-1")
    back(refund, operator)
    execute(order, [refund], operator, bank_ref="TR-2")
    assert reference_matches("TR-۱", -1) == {order.pk: order.order_number}
    assert reference_matches("TR-1", order.pk) == {}
    day = reconciliation(timezone.localdate())
    assert day["repeated"] == [] and len(day["refunds"]) == 2


def test_the_refunds_of_an_order_never_exceed_its_payment_after_a_return(buyer, plan, operator):
    order, refunds = owe(buyer, plan, operator, 2)
    execute(order, refunds, operator)
    back(refunds[0], operator)
    assert sum(Refund.objects.values_list("amount", flat=True)) == order.total_amount
    assert OrderItem.objects.filter(status="CANCELLED").count() == 2


def test_two_transfers_that_share_a_reference_come_back_one_by_one(buyer, plan, operator):
    order, refunds = owe(buyer, plan, operator, 3)
    first = timezone.now()
    # One transfer entered in two parts is one row of the statement, and comes back whole.
    for refund in refunds[:2]:
        execute(order, [refund], operator, bank_ref="TR-1", executed_at=first)
    with time_machine.travel(first + timedelta(days=2), tick=False):
        execute(order, refunds[2:], operator, bank_ref="TR-1", destination_last4="1111")
        assert back(refunds[0], operator) == refunds[:2]
        assert list(Refund.objects.order_by("pk").values_list("status", flat=True)) == [
            "owed",
            "owed",
            "executed",
        ]
        assert back(refunds[2], operator) == refunds[2:]
