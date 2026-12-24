"""SMS attempt logging, privacy, budget-block recording, and SMS.ir quota status."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.db import DatabaseError, IntegrityError
from django.test import RequestFactory
from time_machine import travel

from apps.accounts import services as account_services
from apps.core import ratelimit, sms, sms_log
from apps.core.models import SmsAttempt, SmsCreditReading
from apps.orders.tests.conftest import buyer as buyer
from apps.orders.tests.conftest import encryption_keys as encryption_keys
from apps.orders.tests.conftest import plan as plan
from apps.orders.tests.test_input_clock import operator as operator

NOW = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
PHONE = "09123456789"
CODE = "418305"

pytestmark = pytest.mark.django_db


class FakeConnection:
    calls: list[tuple[str, str, dict, dict]] = []
    reply: tuple[int, object] = (
        200,
        {"status": 1, "message": "موفق", "data": {"messageIds": [86522023], "cost": 1.0}},
    )
    error: Exception | None = None
    sock = None

    def __init__(self, host: str, timeout: float) -> None:
        self.host, self.timeout = host, timeout

    def connect(self) -> None:
        pass

    def request(self, method: str, path: str, body: bytes, headers: dict) -> None:
        if FakeConnection.error is not None:
            raise FakeConnection.error
        FakeConnection.calls.append((method, path, json.loads(body), headers))

    def getresponse(self) -> SimpleNamespace:
        status, body = FakeConnection.reply
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return SimpleNamespace(status=status, read=lambda limit: raw[:limit])

    def close(self) -> None:
        pass


@pytest.fixture
def smsir(settings, monkeypatch):
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "smsir-secret-marker"  # noqa: S105
    settings.SMS_IR_TEMPLATE_ID = ""
    settings.SMS_IR_DELIVERY_TEMPLATE_ID = ""
    settings.SMS_IR_LINE_NUMBER = "500032685089846"
    FakeConnection.calls = []
    FakeConnection.reply = (
        200,
        {"status": 1, "message": "موفق", "data": {"messageIds": [86522023], "cost": 1.0}},
    )
    FakeConnection.error = None
    monkeypatch.setattr(sms, "HTTPSConnection", FakeConnection)
    return FakeConnection


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("09123456789", "09123456789"),
        ("9123456789", "09123456789"),
        ("+98 912-345-6789", "09123456789"),
        ("00989123456789", "09123456789"),
        ("۰۹۱۲۳۴۵۶۷۸۹", "09123456789"),
        ("invalid", ""),
        ("08123456789", ""),
    ],
)
def test_normalize_mobile_canonicalizes_iranian_numbers(raw, expected):
    assert sms_log.normalize_mobile(raw) == expected


def test_sms_attempt_allows_multiple_null_message_ids_but_rejects_duplicates():
    SmsAttempt.objects.create(kind=SmsAttempt.Kind.LOGIN_CODE, status=SmsAttempt.Status.REJECTED)
    SmsAttempt.objects.create(kind=SmsAttempt.Kind.LOGIN_CODE, status=SmsAttempt.Status.UNCERTAIN)
    SmsAttempt.objects.create(
        kind=SmsAttempt.Kind.LOGIN_CODE, status=SmsAttempt.Status.ACCEPTED, message_id=9001
    )
    with pytest.raises(IntegrityError):
        SmsAttempt.objects.create(
            kind=SmsAttempt.Kind.LOGIN_CODE, status=SmsAttempt.Status.ACCEPTED, message_id=9001
        )


def test_bulk_send_records_accepted_attempt_without_phone_or_code(smsir):
    sms.send_code(PHONE, CODE)

    row = SmsAttempt.objects.get()
    assert row.kind == SmsAttempt.Kind.LOGIN_CODE
    assert row.mode == SmsAttempt.Mode.BULK
    assert row.status == SmsAttempt.Status.ACCEPTED
    assert row.http_status == 200
    assert row.provider_status == 1
    assert row.message_id == 86522023
    assert row.cost == Decimal("1.00")
    assert row.recipient_hash == sms_log.phone_fingerprint(PHONE)
    stored = repr(list(SmsAttempt.objects.values()))
    assert PHONE not in stored and CODE not in stored and "smsir-secret-marker" not in stored


def test_verify_send_records_template_mode_and_message_id(smsir, settings):
    settings.SMS_IR_DELIVERY_TEMPLATE_ID = "654321"
    smsir.reply = (
        200,
        {"status": 1, "message": "موفق", "data": {"messageId": 86522024, "cost": 2.0}},
    )

    sms.send_code(PHONE, CODE, kind="delivery_code")

    row = SmsAttempt.objects.get()
    assert row.kind == SmsAttempt.Kind.DELIVERY_CODE
    assert row.mode == SmsAttempt.Mode.VERIFY
    assert row.status == SmsAttempt.Status.ACCEPTED
    assert row.message_id == 86522024
    assert row.cost == Decimal("2.00")


def test_refusal_records_rejected_and_network_error_records_uncertain(smsir):
    smsir.reply = (401, {"status": 0, "message": f"bad key for {PHONE} {CODE}"})
    with pytest.raises(sms.SmsNotSent):
        sms.send_code(PHONE, CODE)

    smsir.error = TimeoutError(f"timeout {PHONE} {CODE}")
    with pytest.raises(sms.SmsNotSent):
        sms.send_code(PHONE, CODE)

    rows = list(SmsAttempt.objects.order_by("id"))
    assert len(rows) == 2
    assert (rows[0].status, rows[0].http_status, rows[0].provider_status) == ("rejected", 401, 0)
    assert (rows[1].status, rows[1].http_status, rows[1].provider_status) == (
        "uncertain",
        None,
        None,
    )
    stored = repr(list(SmsAttempt.objects.values()))
    assert PHONE not in stored and CODE not in stored


def test_database_error_during_sms_logging_never_blocks_send_code(smsir, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise DatabaseError(f"db down for {PHONE} {CODE}")

    monkeypatch.setattr(SmsAttempt.objects, "create", broken)

    sms.send_code(PHONE, CODE)

    assert len(smsir.calls) == 1
    assert PHONE not in caplog.text and CODE not in caplog.text


def test_daily_budget_block_records_blocked_sms_attempt():
    for _ in range(ratelimit.SMS_DAILY_BUDGET.times):
        ratelimit.hit(ratelimit.SMS_DAILY_BUDGET, "shop")
    request = RequestFactory().post("/account/login/code/")
    request.META["REMOTE_ADDR"] = "198.51.100.10"

    with pytest.raises(account_services.CodeNotSent):
        account_services.request_login_code(request, PHONE)

    row = SmsAttempt.objects.get()
    assert row.kind == SmsAttempt.Kind.LOGIN_CODE
    assert row.status == SmsAttempt.Status.BLOCKED
    assert row.recipient_hash == sms_log.phone_fingerprint(PHONE)


@pytest.mark.parametrize(
    "credit, outcome, elapsed, expected_error, expected_low",
    [
        (Decimal("385.00"), SmsCreditReading.Outcome.READ, 0, "", False),
        (Decimal("49.50"), SmsCreditReading.Outcome.READ, 0, "", True),
        (Decimal("0.00"), SmsCreditReading.Outcome.READ, 0, "empty", False),
        (Decimal("385.00"), SmsCreditReading.Outcome.READ, 15, "stale", False),
        (None, SmsCreditReading.Outcome.FAILED, 0, "failed", False),
    ],
)
def test_sms_usage_classifies_credit_staleness_and_failures(
    smsir, credit, outcome, elapsed, expected_error, expected_low
):
    with travel(NOW, tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW,
            read_at=NOW,
            credit=credit,
            outcome=outcome,
        )
    with travel(NOW + timedelta(minutes=elapsed), tick=False):
        state = sms_log.usage()
    assert state["provider_enabled"] is True
    assert state["provider_error"] == expected_error
    assert state["low_credit"] is expected_low
    assert state["daily_limit"] == ratelimit.SMS_DAILY_BUDGET.times
    assert state["daily_remaining"] == ratelimit.SMS_DAILY_BUDGET.times
    assert state["login_mode"] == "bulk"
    assert state["delivery_mode"] == "bulk"


def test_delivery_code_shop_cap_refusal_persists_outside_rolled_back_transaction(
    buyer, plan, operator
):
    from django.core.exceptions import ValidationError

    from apps.orders import proof
    from apps.orders.tests.test_customer_delivery import give_phone
    from apps.orders.tests.test_delivery import deliver, queued

    order, item = queued(buyer, plan, operator)
    deliver(item, operator)
    give_phone(order, buyer)
    order.refresh_from_db()
    for _ in range(ratelimit.SMS_DAILY_BUDGET.times):
        ratelimit.hit(ratelimit.SMS_DAILY_BUDGET, "shop")

    with pytest.raises(ValidationError):
        proof.request_code(
            order_id=order.pk,
            actor=buyer,
            session_key="sess-1",
            ip="198.51.100.11",
            channel="sms",
        )

    row = SmsAttempt.objects.get()
    assert row.kind == SmsAttempt.Kind.DELIVERY_CODE
    assert row.status == SmsAttempt.Status.BLOCKED
    assert row.recipient_hash == sms_log.phone_fingerprint(order.placement_phone)


def test_login_cap_refusal_respects_tighter_limits_and_bounds_repeated_blocked_rows():
    for _ in range(ratelimit.SMS_DAILY_BUDGET.times):
        ratelimit.hit(ratelimit.SMS_DAILY_BUDGET, "shop")
    request = RequestFactory().post("/account/login/code/")
    request.META["REMOTE_ADDR"] = "198.51.100.12"

    # Tighter per-phone cooldown already exhausted: refusal raises without logging a shop-cap row.
    ratelimit.hit(ratelimit.OTP_REQUESTS_PER_PHONE_COOLDOWN, PHONE)
    with pytest.raises(account_services.CodeNotSent):
        account_services.request_login_code(request, PHONE)
    assert not SmsAttempt.objects.exists()

    # Fresh phone hitting the full shop cap repeatedly logs at most one blocked row per window.
    other = "09123450000"
    for _ in range(5):
        with pytest.raises(account_services.CodeNotSent):
            account_services.request_login_code(request, other)
    assert SmsAttempt.objects.filter(status=SmsAttempt.Status.BLOCKED).count() == 1


def test_provider_sync_arriving_before_local_send_merges_kind_and_mode_without_losing_delivery(
    smsir, settings
):
    settings.SMS_IR_DELIVERY_TEMPLATE_ID = "654321"
    smsir.reply = (
        200,
        {"status": 1, "message": "موفق", "data": {"messageId": 86522024, "cost": 2.0}},
    )
    SmsAttempt.objects.create(
        kind=SmsAttempt.Kind.PROVIDER_SYNC,
        mode=SmsAttempt.Mode.UNKNOWN,
        recipient_hash="",
        status=SmsAttempt.Status.ACCEPTED,
        message_id=86522024,
        delivery_state=SmsAttempt.DeliveryState.DELIVERED,
        delivery_at=NOW,
        cost=Decimal("2.00"),
    )

    sms.send_code(PHONE, CODE, kind="delivery_code")

    row = SmsAttempt.objects.get()
    assert row.kind == SmsAttempt.Kind.DELIVERY_CODE
    assert row.mode == SmsAttempt.Mode.VERIFY
    assert row.delivery_state == SmsAttempt.DeliveryState.DELIVERED
    assert row.delivery_at == NOW
    assert row.recipient_hash == sms_log.phone_fingerprint(PHONE)


def test_sms_logging_sets_short_statement_and_lock_timeouts_on_postgres():
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        sms_log.record_attempt(
            PHONE,
            kind=SmsAttempt.Kind.LOGIN_CODE,
            mode=SmsAttempt.Mode.BULK,
            status=SmsAttempt.Status.ACCEPTED,
        )

    sql = "\n".join(entry["sql"] for entry in queries)
    assert "statement_timeout" in sql and "lock_timeout" in sql
