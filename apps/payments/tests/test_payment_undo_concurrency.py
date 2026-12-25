"""An undoing that meets a delivery, a cancellation, a payment or itself, on real connections."""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event

import pytest

from apps.accounts.models import User
from apps.catalog.models import Plan
from apps.orders import services as orders
from apps.orders.tests.test_delivery import deliver, queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_lifecycle_concurrency import in_connection, wait_for_lock
from apps.orders.tests.test_paid_cancellation import cancel
from apps.payments import services
from apps.payments.models import Payment, Refund

pytestmark = pytest.mark.django_db(transaction=True)


def meet(monkeypatch, holder, leading, following):
    """Runs `leading` up to the end of `holder`, starts `following`, then lets both finish."""
    module, name = holder
    entered, release, pids = Event(), Event(), Queue()
    original = getattr(module, name)

    def held(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(module, name, held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(in_connection, pids, leading)
        first = pids.get(timeout=10)
        assert entered.wait(10)
        monkeypatch.setattr(module, name, original)
        follower = pool.submit(in_connection, pids, following)
        second = pids.get(timeout=10)
        try:
            wait_for_lock(second, first)
        finally:
            release.set()
        # `in_connection` answers None for a refusal.
        return leader.result(timeout=10) is not None, follower.result(timeout=10) is not None


@pytest.mark.parametrize("other", ["deliver", "cancel"])
@pytest.mark.parametrize("undo_first", [True, False])
def test_undoing_and_the_orders_next_step_never_both_happen(
    buyer, plan, operator, monkeypatch, other, undo_first
):
    order, item = queued(buyer, plan, operator)
    payment = Payment.objects.get()

    def undo():
        return services.undo_payment(payment_id=payment.pk, actor=operator, reason="اشتباه")

    # Read before the race, as the operator's open page has it.
    seen = item.events.latest("pk").pk

    def step():
        return (deliver if other == "deliver" else cancel)(item, operator, expected_event_id=seen)

    if undo_first:
        done = meet(monkeypatch, (services, "mark_order_unpaid"), undo, step)
    else:
        name = "_write_set" if other == "deliver" else "_cancel_paid"
        done = meet(monkeypatch, (orders, name), step, undo)
    assert done == (True, False)
    payment.refresh_from_db()
    item = order.items.get()
    if undo_first:
        assert (payment.status, item.status, item.paid_at) == ("undone", "PENDING_PAYMENT", None)
        assert not Refund.objects.exists() and item.delivered_at is None
    else:
        ended = {"deliver": "DELIVERED", "cancel": "CANCELLED"}[other]
        assert (payment.status, item.status) == ("verified", ended)
        assert Refund.objects.count() == (other == "cancel")


def test_two_presses_at_once_undo_it_once(buyer, plan, operator, monkeypatch):
    order, item = queued(buyer, plan, operator)
    payment = Payment.objects.get()

    def undo():
        return services.undo_payment(payment_id=payment.pk, actor=operator, reason="اشتباه")

    assert meet(monkeypatch, (services, "mark_order_unpaid"), undo, undo) == (True, False)
    assert Payment.objects.get().status == "undone"
    assert item.events.filter(to_status="PENDING_PAYMENT", from_status="QUEUED").count() == 1


def test_a_buyer_waits_for_the_unit_an_order_closed_again_gives_back(
    buyer, plan, operator, monkeypatch
):
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=1)
    order = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 1)])
    orders.cancel_unpaid_order(order_id=order.pk, actor=buyer)
    payment = services.record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="TR-1"
    )
    other = User.objects.create_user("other@example.test")

    def undo():
        return services.undo_payment(payment_id=payment.pk, actor=operator, reason="اشتباه")

    def buy():
        return orders.place_order(user=other, lines=[orders.OrderLine(plan, 1)])

    assert meet(monkeypatch, (services, "mark_order_unpaid"), undo, buy) == (True, True)
    assert Plan.objects.get(pk=plan.pk).stock_quantity == 0
    assert order.items.get().status == "CANCELLED"
