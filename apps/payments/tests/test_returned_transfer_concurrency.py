"""A returned transfer that meets itself or the next transfer, on real connections."""

import pytest

from apps.orders.tests.test_input_clock import event_id
from apps.orders.tests.test_input_clock import operator as operator
from apps.payments import services
from apps.payments.models import Refund, ReturnedTransfer
from apps.payments.tests.test_payment_undo_concurrency import meet
from apps.payments.tests.test_refund_execution import execute
from apps.payments.tests.test_returned_transfer import back, owe

pytestmark = pytest.mark.django_db(transaction=True)


def test_two_presses_at_once_record_it_once(buyer, plan, operator, monkeypatch):
    order, refunds = owe(buyer, plan, operator, 2)
    execute(order, refunds, operator)
    # Each owner's page may stand on another product of the same transfer.
    pages = [event_id(row.order_item) for row in refunds]
    done = meet(
        monkeypatch,
        (services, "mark_item_owed_again"),
        lambda: back(refunds[0], operator, seen=pages[0]),
        lambda: back(refunds[1], operator, seen=pages[1]),
    )
    assert done == (True, False)
    assert Refund.objects.filter(status="owed").count() == 2
    assert ReturnedTransfer.objects.count() == 2


def test_the_next_transfer_waits_for_the_return_of_the_first(buyer, plan, operator, monkeypatch):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator, bank_ref="TR-1")
    seen = event_id(refund.order_item)
    done = meet(
        monkeypatch,
        (services, "mark_item_owed_again"),
        lambda: back(refund, operator, seen=seen),
        lambda: execute(order, [refund], operator, bank_ref="TR-2"),
    )
    assert done == (True, True)
    assert Refund.objects.get().bank_ref == "TR-2"
    assert ReturnedTransfer.objects.get().bank_ref == "TR-1"
    assert order.items.get().status == "REFUNDED"


def test_a_return_that_waited_for_the_next_transfer_does_not_take_it_back(
    buyer, plan, operator, monkeypatch
):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator, bank_ref="TR-1")
    seen = event_id(refund.order_item)
    back(refund, operator, seen=seen)
    done = meet(
        monkeypatch,
        (services, "mark_item_refunded"),
        lambda: execute(order, [refund], operator, bank_ref="TR-2"),
        lambda: back(refund, operator, seen=seen),
    )
    assert done == (True, False)
    assert Refund.objects.get().bank_ref == "TR-2" and ReturnedTransfer.objects.count() == 1
