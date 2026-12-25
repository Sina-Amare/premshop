"""Two steps that meet over the same money of the list, on real connections."""

import pytest

from apps.orders.tests.test_input_clock import operator as operator
from apps.payments import services
from apps.payments.models import Payment, UnmatchedMoney
from apps.payments.tests.test_payment_undo import place
from apps.payments.tests.test_payment_undo_concurrency import meet
from apps.payments.tests.test_unmatched_money import drop, give_back, listed, paid, use

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("first", ["use", "give_back", "drop"])
def test_money_is_closed_once(buyer, plan, operator, monkeypatch, first):
    order = place(buyer, plan)
    paid(order, operator)
    row = listed(operator)
    ways = {
        "use": lambda: use(row, operator, order),
        "give_back": lambda: give_back(row, operator),
        "drop": lambda: drop(row, operator),
    }
    second = next(name for name in ways if name != first)
    done = meet(monkeypatch, (services, "_close_money"), ways[first], ways[second])
    assert done == (True, False)
    ended = {"use": "used", "give_back": "returned", "drop": "mistake"}[first]
    assert UnmatchedMoney.objects.get().status == ended


def test_the_same_line_typed_twice_at_once_is_listed_once(operator, monkeypatch):
    def enter():
        return listed(operator)

    assert meet(monkeypatch, (UnmatchedMoney.objects, "create"), enter, enter) == (True, False)
    assert UnmatchedMoney.objects.count() == 1


def test_two_amounts_never_count_more_than_their_payment(buyer, plan, operator, monkeypatch):
    order = place(buyer, plan)
    paid(order, operator)
    rows = [listed(operator, int(order.total_amount), f"TR-{n}") for n in (1, 2)]
    done = meet(
        monkeypatch,
        (services, "_close_money"),
        lambda: use(rows[0], operator, order),
        lambda: use(rows[1], operator, order),
    )
    assert done == (True, False)
    assert list(UnmatchedMoney.objects.order_by("pk").values_list("status", flat=True)) == [
        "used",
        "open",
    ]


@pytest.mark.parametrize("undo_first", [True, False])
def test_money_used_for_a_payment_never_outlives_it(buyer, plan, operator, monkeypatch, undo_first):
    order = place(buyer, plan)
    payment = paid(order, operator)
    row = listed(operator)

    def undo():
        return services.undo_payment(payment_id=payment.pk, actor=operator, reason="اشتباه")

    def close():
        return use(row, operator, order)

    if undo_first:
        done = meet(monkeypatch, (services, "mark_order_unpaid"), undo, close)
        assert done == (True, False)
    else:
        done = meet(monkeypatch, (services, "_close_money"), close, undo)
        assert done == (True, True)
    row.refresh_from_db()
    assert Payment.objects.get().status == "undone"
    assert (row.status, row.payment, row.closed_at) == ("open", None, None)
