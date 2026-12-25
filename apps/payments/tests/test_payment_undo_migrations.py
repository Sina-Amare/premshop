"""The undoing's tables go back while nothing was undone, and the running version keeps working."""

import pytest
from django.db import IntegrityError, connection
from django.db.migrations.executor import MigrationExecutor

from apps.notifications.models import Notification
from apps.orders.tests.test_delivery import queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.payments.models import Payment
from apps.payments.services import undo_payment

pytestmark = pytest.mark.django_db(transaction=True)

PAYMENTS = [("payments", "0005_panel_names")]


def back_to(target):
    executor = MigrationExecutor(connection)
    executor.migrate(target)
    return executor.loader.project_state(target).apps


def forward():
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


def test_the_payment_table_goes_back_and_forth_with_its_payments(buyer, plan, operator):
    order, _ = queued(buyer, plan, operator)
    before = Payment.objects.values("amount", "bank_ref", "verified_at", "matched_by").get()
    try:
        old = back_to(PAYMENTS).get_model("payments", "Payment")
        assert old.objects.values(*before).get() == before
    finally:
        forward()
    payment = Payment.objects.get()
    undo_payment(payment_id=payment.pk, actor=operator, reason="اشتباه")
    assert Payment.objects.values(*before).get() == before


def test_the_payment_table_does_not_go_back_over_an_undone_payment(buyer, plan, operator):
    queued(buyer, plan, operator)
    undo_payment(payment_id=Payment.objects.get().pk, actor=operator, reason="اشتباه")
    try:
        with pytest.raises(IntegrityError):
            back_to(PAYMENTS)
    finally:
        forward()
    assert Payment.objects.get().undo_reason == "اشتباه"


def test_the_version_before_it_still_records_a_payment(buyer, plan, operator):
    """It names none of the new columns, so each needs a default the database gives."""
    order, _ = queued(buyer, plan, operator)
    undo_payment(payment_id=Payment.objects.get().pk, actor=operator, reason="اشتباه")
    old = (
        MigrationExecutor(connection)
        .loader.project_state(PAYMENTS)
        .apps.get_model("payments", "Payment")
    )
    row = old.objects.create(
        order_id=order.pk, method="manual", amount=1, bank_ref="TR-2", matched_by_id=operator.pk
    )
    assert Payment.objects.get(pk=row.pk).undo_reason == ""


def test_the_new_message_type_goes_back_even_with_such_a_message(buyer, plan, operator):
    queued(buyer, plan, operator)
    undo_payment(payment_id=Payment.objects.get().pk, actor=operator, reason="اشتباه")
    assert Notification.objects.filter(template_name="payment_undone").exists()
    before = [("notifications", "0009_renewal_reminder")]
    try:
        old = back_to(before).get_model("notifications", "Notification")
        assert not old.objects.filter(template_name="payment_undone").exists()
        assert old.objects.exists()  # the other messages stay
    finally:
        forward()
