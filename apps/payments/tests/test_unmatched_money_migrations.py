"""The list's table goes back while it is empty, and never over money the shop still knows of."""

import pytest
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction

from apps.orders.tests.test_input_clock import operator as operator
from apps.payments.models import UnmatchedMoney
from apps.payments.tests.test_payment_undo import place
from apps.payments.tests.test_payment_undo_migrations import back_to, forward
from apps.payments.tests.test_unmatched_money import drop, listed, paid

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("payments", "0007_returned_transfer")]
ONE_ROW_A_LINE = [("payments", "0008_unmatched_money")]


def test_the_table_goes_back_and_forth_and_its_rules_with_it(buyer, plan, operator):
    try:
        back_to(BEFORE)
        assert "payments_unmatchedmoney" not in connection.introspection.table_names()
        paid(place(buyer, plan), operator)  # payments go on without it
    finally:
        forward()
    listed(operator)
    with pytest.raises(DatabaseError), transaction.atomic():
        UnmatchedMoney.objects.all().delete()


@pytest.mark.parametrize("closed", [False, True])
def test_the_table_does_not_go_back_over_a_row(operator, closed):
    row = listed(operator)
    if closed:
        drop(row, operator)
    try:
        with pytest.raises(DatabaseError):
            back_to(BEFORE)
    finally:
        forward()
    assert UnmatchedMoney.objects.count() == 1


def test_the_rule_of_equal_rows_goes_back_and_forth_with_the_rows(buyer, plan, operator):
    order = place(buyer, plan)
    rows = {listed(operator).pk, listed(operator, 20_000, order_id=order.pk).pk}
    try:
        back_to(ONE_ROW_A_LINE)
        with pytest.raises(ValidationError, match="همین پول قبلاً"):
            listed(operator, order_id=order.pk)
    finally:
        forward()
    rows.add(listed(operator, order_id=order.pk).pk)
    with pytest.raises(ValidationError, match="همین پول قبلاً"):
        listed(operator)
    # Two equal rows are money of two orders: the rule before them would forget one.
    try:
        with pytest.raises(DatabaseError):
            back_to(ONE_ROW_A_LINE)
    finally:
        forward()
    assert set(UnmatchedMoney.objects.values_list("pk", flat=True)) == rows
