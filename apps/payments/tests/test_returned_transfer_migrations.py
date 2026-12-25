"""The returned transfer's table goes back while it is empty, and the running version keeps working."""

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from apps.notifications.models import Notification
from apps.orders.tests.test_input_clock import operator as operator
from apps.payments.models import Refund, ReturnedTransfer
from apps.payments.tests.test_payment_undo_migrations import back_to, forward
from apps.payments.tests.test_refund_execution import execute
from apps.payments.tests.test_returned_transfer import back, owe

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("payments", "0006_undone_payment")]


def test_the_table_goes_back_and_forth_and_its_rules_with_it(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator)
    owed = {"status": "owed", "destination_kind": "", "destination_last4": "", "bank_ref": ""}
    try:
        old = back_to(BEFORE).get_model("payments", "Refund").objects
        with pytest.raises(IntegrityError, match="never changes"), transaction.atomic():
            old.update(**owed, executed_by=None, executed_at=None)
    finally:
        forward()
    back(refund, operator)
    assert Refund.objects.get().status == "owed"


def test_the_table_does_not_go_back_over_a_returned_transfer(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator)
    back(refund, operator)
    try:
        with pytest.raises(IntegrityError):
            back_to(BEFORE)
    finally:
        forward()
    assert ReturnedTransfer.objects.exists()


def test_the_version_before_it_still_sends_a_refund_that_came_back(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator)
    back(refund, operator)
    old = (
        MigrationExecutor(connection)
        .loader.project_state(BEFORE)
        .apps.get_model("payments", "Refund")
    )
    old.objects.update(
        status="executed",
        destination_kind="card",
        destination_last4="1111",
        bank_ref="TR-2",
        executed_by_id=operator.pk,
        executed_at=timezone.now(),
    )
    order.items.update(status="REFUNDED")
    assert Refund.objects.get().bank_ref == "TR-2"


def test_the_new_message_type_goes_back_even_with_such_a_message(buyer, plan, operator):
    order, [refund] = owe(buyer, plan, operator)
    execute(order, [refund], operator)
    back(refund, operator)
    assert Notification.objects.filter(template_name="refund_returned").exists()
    try:
        old = back_to([("notifications", "0010_payment_undone")]).get_model(
            "notifications", "Notification"
        )
        assert not old.objects.filter(template_name="refund_returned").exists()
        assert old.objects.exists()  # the other messages stay
    finally:
        forward()
