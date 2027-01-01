"""The alarm outside hears from the panel's own facts whether the automatic work goes on."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from io import StringIO

import pytest
import time_machine
from django.core.management import call_command
from django.utils import timezone

from apps.catalog import supplier_feed
from apps.core import workers
from apps.core.models import SmsAttempt, SmsCreditReading
from apps.notifications.models import Notification
from apps.orders import work
from apps.orders.models import UnpaidExpirySweep
from apps.orders.services import OrderLine, place_order

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def connected(monkeypatch):
    monkeypatch.setattr(supplier_feed, "configured_connections", lambda: {"first": object()})


def swept() -> None:
    UnpaidExpirySweep.objects.create(
        pk=1, last_success_at=timezone.now(), processed_count=0, overdue_count=0
    )


def asked() -> list[str]:
    out = StringIO()
    call_command("check_automatic_work", stdout=out)
    return out.getvalue().split()


def test_nothing_is_said_while_everything_runs():
    swept()
    workers.mark_seen(workers.ORDERS)
    workers.mark_seen(workers.SUPPLIERS)
    assert asked() == []


def test_a_program_that_is_off_is_named_and_the_check_it_runs_is_not():
    with time_machine.travel(timezone.now(), tick=False) as clock:
        swept()
        workers.mark_seen(workers.ORDERS)
        workers.mark_seen(workers.SUPPLIERS)
        clock.shift(work.EXPIRY_CHECK_LIMIT + timedelta(seconds=1))
        assert asked() == ["worker", "supplier-worker"]


def test_a_check_that_fails_while_its_program_runs_is_named_by_itself():
    with time_machine.travel(timezone.now(), tick=False) as clock:
        swept()
        clock.shift(work.EXPIRY_CHECK_LIMIT + timedelta(seconds=1))
        workers.mark_seen(workers.ORDERS)
        workers.mark_seen(workers.SUPPLIERS)
        assert asked() == ["unpaid-orders"]


def test_a_shop_that_reads_no_suppliers_list_has_nothing_off_there(monkeypatch):
    monkeypatch.setattr(supplier_feed, "configured_connections", dict)
    swept()
    workers.mark_seen(workers.ORDERS)
    assert asked() == []


@pytest.mark.parametrize(("credit", "said"), [(0, ["sms-credit"]), (49, ["sms-credit"]), (50, [])])
def test_sms_credit_is_named_before_new_customers_can_no_longer_sign_in(settings, credit, said):
    settings.SMS_BACKEND, settings.SMS_IR_API_KEY = "smsir", "test-smsir-key"
    settings.SMS_IR_LINE_NUMBER = "500032685089846"
    swept()
    workers.mark_seen(workers.ORDERS)
    workers.mark_seen(workers.SUPPLIERS)
    now = timezone.now()
    SmsCreditReading.objects.create(
        started_at=now, read_at=now, credit=Decimal(credit), outcome="read"
    )
    assert asked() == said


def test_mail_that_no_longer_goes_out_is_named_and_one_bad_mailbox_is_not(buyer, plan):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    Notification.objects.all().delete()
    swept()
    workers.mark_seen(workers.ORDERS)
    workers.mark_seen(workers.SUPPLIERS)

    def message(key, **values):
        return Notification.objects.create(
            order=order,
            dedupe_key=key,
            template_name="purchase_confirmation",
            channel="email",
            recipient="buyer@example.test",
            **values,
        )

    now = timezone.now()
    waiting = message("waits", attempts=3, next_attempt_at=now)
    assert asked() == []
    waiting.attempts = 4
    waiting.save()
    assert asked() == ["mail"]
    # Mail still leaves, so it is this one address that does not take it.
    message("went", status="sent", sent_at=now)
    assert asked() == []


def test_codes_that_sms_ir_refuses_are_named_from_the_third_in_a_row():
    swept()
    workers.mark_seen(workers.ORDERS)
    workers.mark_seen(workers.SUPPLIERS)

    def code(status: str, phone: str = "one", **more: object) -> None:
        kind = SmsAttempt.Kind.LOGIN_CODE
        SmsAttempt.objects.create(kind=kind, status=status, recipient_hash=phone, **more)

    for _ in range(4):
        code(SmsAttempt.Status.REJECTED)
    assert asked() == []  # one person who tries again and again
    code(SmsAttempt.Status.ACCEPTED)
    code(SmsAttempt.Status.REJECTED)
    code(SmsAttempt.Status.UNCERTAIN)
    assert asked() == []
    code(SmsAttempt.Status.REJECTED, "two")
    code(SmsAttempt.Status.BLOCKED)
    assert asked() == ["sms-refused"]
    code(SmsAttempt.Status.ACCEPTED)
    assert asked() == []
    SmsAttempt.objects.all().delete()
    for phone in ("one", "two", "three"):
        code(SmsAttempt.Status.REJECTED, phone, created_at=timezone.now() - timedelta(hours=3))
    assert asked() == []
