"""The list's table goes back while it is empty, and never over money the shop still knows of."""

import pytest
from django.db import DatabaseError, connection, transaction

from apps.orders.tests.test_input_clock import operator as operator
from apps.payments.models import UnmatchedMoney
from apps.payments.tests.test_payment_undo import place
from apps.payments.tests.test_payment_undo_migrations import back_to, forward
from apps.payments.tests.test_unmatched_money import drop, listed, paid

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("payments", "0007_returned_transfer")]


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
