"""SMS.ir credit and delivery-report polling, throttling, redaction, and retention."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.client import IncompleteRead
from types import SimpleNamespace
from typing import Any

import pytest
from time_machine import travel

from apps.core import sms_log, sms_status, tasks
from apps.core.models import SmsAttempt, SmsCreditReading

NOW = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
SECRET_KEY = "smsir-poll-secret-marker"  # noqa: S105
pytestmark = pytest.mark.django_db


class FakeConnection:
    routes: dict[str, Any] = {}
    calls: list[tuple[str, str, dict[str, str]]] = []
    error: Exception | None = None

    def __init__(self, host: str, timeout: float) -> None:
        self.host, self.timeout = host, timeout
        self._path = ""

    def request(self, method: str, path: str, headers: dict[str, str]) -> None:
        if FakeConnection.error is not None:
            raise FakeConnection.error
        FakeConnection.calls.append((method, path, headers))
        self._path = path

    def getresponse(self) -> SimpleNamespace:
        prefix = self._path.split("?", 1)[0]
        handler = FakeConnection.routes[prefix]
        status, body = handler(self._path) if callable(handler) else handler
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return SimpleNamespace(status=status, read=lambda limit=None: raw[:limit] if limit else raw)

    def close(self) -> None:
        pass


@pytest.fixture
def smsir(settings, monkeypatch):
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = SECRET_KEY
    settings.SMS_IR_LINE_NUMBER = "500032685089846"
    FakeConnection.calls = []
    FakeConnection.error = None
    FakeConnection.routes = {
        "/v1/credit": (200, {"status": 1, "message": "موفق", "data": 385.5}),
        "/v1/send/live": (200, {"status": 1, "message": "موفق", "data": []}),
        "/v1/send/archive": (200, {"status": 1, "message": "موفق", "data": []}),
    }
    monkeypatch.setattr(sms_status, "HTTPSConnection", FakeConnection)
    return FakeConnection


def test_successful_poll_syncs_credit_live_and_archive_without_leaking_text_or_mobile(
    smsir, caplog
):
    existing = SmsAttempt.objects.create(
        kind=SmsAttempt.Kind.LOGIN_CODE,
        mode=SmsAttempt.Mode.BULK,
        status=SmsAttempt.Status.ACCEPTED,
        recipient_hash=sms_log.phone_fingerprint("09123456789"),
        message_id=901,
        created_at=NOW - timedelta(minutes=2),
    )
    send_ts = int((NOW - timedelta(minutes=2)).timestamp())
    delivered_ts = int((NOW - timedelta(minutes=1)).timestamp())
    old_ts = int((NOW - timedelta(days=5)).timestamp())
    smsir.routes["/v1/send/live"] = (
        200,
        {
            "status": 1,
            "data": [
                {
                    "messageId": 901,
                    "mobile": 9123456789,
                    "messageText": "کد ورود: 999888",
                    "sendDateTime": send_ts,
                    "deliveryDateTime": delivered_ts,
                    "deliveryState": 1,
                    "cost": 1.0,
                }
            ],
        },
    )
    smsir.routes["/v1/send/archive"] = (
        200,
        {
            "status": 1,
            "data": [
                {
                    "messageId": 801,
                    "mobile": 9120001122,
                    "messageText": "کد تحویل: 777666",
                    "sendDateTime": old_ts,
                    "deliveryDateTime": None,
                    "deliveryState": 7,
                    "cost": 2.0,
                }
            ],
        },
    )

    with travel(NOW, tick=False):
        assert sms_status.poll() is True

    reading = SmsCreditReading.objects.get()
    assert reading.outcome == SmsCreditReading.Outcome.READ
    assert reading.credit == Decimal("385.50")
    assert reading.archive_synced_at == NOW

    existing.refresh_from_db()
    assert existing.kind == SmsAttempt.Kind.LOGIN_CODE
    assert existing.mode == SmsAttempt.Mode.BULK
    assert existing.delivery_state == SmsAttempt.DeliveryState.DELIVERED
    assert existing.delivery_at == datetime.fromtimestamp(delivered_ts, UTC)
    assert existing.cost == Decimal("1.00")

    synced = SmsAttempt.objects.get(message_id=801)
    assert synced.kind == SmsAttempt.Kind.PROVIDER_SYNC
    assert synced.status == SmsAttempt.Status.ACCEPTED
    assert synced.delivery_state == SmsAttempt.DeliveryState.BLACKLISTED
    assert synced.cost == Decimal("2.00")
    assert synced.recipient_hash == sms_log.phone_fingerprint("09120001122")

    dumped = repr(list(SmsAttempt.objects.values())) + repr(list(SmsCreditReading.objects.values()))
    for secret in ("999888", "777666", "9123456789", "9120001122", SECRET_KEY):
        assert secret not in dumped and secret not in caplog.text


def test_archive_is_throttled_and_429_preserves_credit_and_last_sync(smsir):
    with travel(NOW, tick=False):
        assert sms_status.poll() is True
    assert [path.split("?")[0] for _, path, _ in smsir.calls] == [
        "/v1/credit",
        "/v1/send/live",
        "/v1/send/archive",
    ]

    smsir.calls.clear()
    with travel(NOW + timedelta(minutes=5), tick=False):
        assert sms_status.poll() is True
    assert [path.split("?")[0] for _, path, _ in smsir.calls] == ["/v1/credit", "/v1/send/live"]

    smsir.calls.clear()
    smsir.routes["/v1/credit"] = (200, {"status": 1, "data": 384})
    smsir.routes["/v1/send/archive"] = (429, {"status": 20, "message": "rate limit"})
    with travel(NOW + timedelta(minutes=16), tick=False):
        assert sms_status.poll() is False
    assert [path.split("?")[0] for _, path, _ in smsir.calls] == [
        "/v1/credit",
        "/v1/send/live",
        "/v1/send/archive",
    ]
    latest = SmsCreditReading.objects.order_by("-started_at", "-id").first()
    assert latest is not None
    assert latest.outcome == SmsCreditReading.Outcome.READ
    assert latest.credit == Decimal("384.00")
    assert latest.archive_synced_at == NOW
    assert latest.archive_attempted_at == NOW + timedelta(minutes=16)


@pytest.mark.parametrize("failure", ["invalid", "negative", "bool", "http500", "timeout", "cut"])
def test_failed_credit_poll_records_failed_without_key_or_raw_reply(smsir, caplog, failure):
    if failure == "invalid":
        smsir.routes["/v1/credit"] = (200, {"status": 1, "data": f"raw-reply {SECRET_KEY}"})
    elif failure == "negative":
        smsir.routes["/v1/credit"] = (200, {"status": 1, "data": -5})
    elif failure == "bool":
        smsir.routes["/v1/credit"] = (200, {"status": 1, "data": True})
    elif failure == "http500":
        smsir.routes["/v1/credit"] = (500, f"raw-reply {SECRET_KEY}".encode())
    elif failure == "timeout":
        smsir.error = TimeoutError(f"raw-reply {SECRET_KEY}")
    else:
        smsir.error = IncompleteRead(f"raw-reply {SECRET_KEY}".encode())

    with travel(NOW, tick=False):
        assert sms_status.poll() is False

    reading = SmsCreditReading.objects.get()
    assert reading.outcome == SmsCreditReading.Outcome.FAILED
    assert reading.credit is None
    stored = repr(list(SmsCreditReading.objects.values()))
    assert "raw-reply" not in stored and SECRET_KEY not in stored
    assert "raw-reply" not in caplog.text and SECRET_KEY not in caplog.text


def test_poll_is_noop_when_smsir_disabled(settings, monkeypatch):
    called = []
    monkeypatch.setattr(sms_status, "HTTPSConnection", lambda *a, **kw: called.append(a))
    settings.SMS_BACKEND = "fake"
    settings.SMS_IR_API_KEY = SECRET_KEY
    assert sms_status.poll() is False
    assert not called and not SmsCreditReading.objects.exists()


def test_clean_mail_attempts_purges_old_sms_rows_and_keeps_recent():
    with travel(NOW, tick=False):
        old_attempt = SmsAttempt.objects.create(
            kind=SmsAttempt.Kind.LOGIN_CODE,
            status=SmsAttempt.Status.ACCEPTED,
            created_at=NOW - timedelta(days=91),
        )
        recent_attempt = SmsAttempt.objects.create(
            kind=SmsAttempt.Kind.LOGIN_CODE,
            status=SmsAttempt.Status.ACCEPTED,
            created_at=NOW - timedelta(days=10),
        )
        old_reading = SmsCreditReading.objects.create(
            started_at=NOW - timedelta(days=91),
            read_at=NOW - timedelta(days=91),
            credit=Decimal("100"),
        )
        recent_reading = SmsCreditReading.objects.create(
            started_at=NOW - timedelta(days=1),
            read_at=NOW - timedelta(days=1),
            credit=Decimal("385"),
        )

        tasks.clean_mail_attempts.call_local()

    assert not SmsAttempt.objects.filter(pk=old_attempt.pk).exists()
    assert SmsAttempt.objects.filter(pk=recent_attempt.pk).exists()
    assert not SmsCreditReading.objects.filter(pk=old_reading.pk).exists()
    assert SmsCreditReading.objects.filter(pk=recent_reading.pk).exists()


def test_read_sms_status_task_calls_poll(monkeypatch):
    seen = []
    monkeypatch.setattr(sms_status, "poll", lambda: seen.append(True))
    tasks.read_sms_status.call_local()
    assert seen == [True]


def test_report_failures_and_storage_errors_preserve_credit_and_flag_report_unhealthy(
    smsir, monkeypatch
):
    from django.db import DatabaseError

    smsir.routes["/v1/send/live"] = (503, {"status": 0, "message": "unavailable"})
    smsir.routes["/v1/send/archive"] = (503, {"status": 0, "message": "unavailable"})
    with travel(NOW, tick=False):
        result = sms_status.poll()
        assert result is False
        state = sms_log.usage()

    reading = SmsCreditReading.objects.get()
    assert reading.outcome == SmsCreditReading.Outcome.READ
    assert reading.credit == Decimal("385.50")
    assert reading.live_outcome == SmsCreditReading.Outcome.FAILED
    assert reading.archive_outcome == SmsCreditReading.Outcome.FAILED
    assert state["provider_error"] == ""
    assert state["report_error"] == "failed"
    assert state["warning"] is True

    # Storage failure while saving report rows still persists the credit reading.
    smsir.routes["/v1/send/live"] = (
        200,
        {
            "status": 1,
            "data": [
                {
                    "messageId": 9991,
                    "mobile": 9123456789,
                    "sendDateTime": int(NOW.timestamp()),
                    "deliveryState": 1,
                    "cost": 1.0,
                }
            ],
        },
    )
    monkeypatch.setattr(
        sms_status,
        "_upsert_provider_rows",
        lambda rows: (_ for _ in ()).throw(DatabaseError("write failed")),
    )
    with travel(NOW + timedelta(minutes=5), tick=False):
        assert sms_status.poll() is False
        state2 = sms_log.usage()
    assert SmsCreditReading.objects.count() == 2
    assert state2["credit"] == Decimal("385.50")
    assert state2["report_error"] == "failed"


def test_report_pagination_imports_beyond_100_rows(smsir):
    base_ts = int(NOW.timestamp())

    def make_items(start: int, count: int) -> list[dict[str, object]]:
        return [
            {
                "messageId": start + i,
                "mobile": 9123456789,
                "sendDateTime": base_ts - i,
                "deliveryState": 1,
                "cost": 1.0,
            }
            for i in range(count)
        ]

    def live_pages(path: str) -> tuple[int, dict[str, object]]:
        if "pageNumber=1" in path:
            return 200, {"status": 1, "data": make_items(1000, 100)}
        return 200, {"status": 1, "data": make_items(1100, 1)}

    def archive_pages(path: str) -> tuple[int, dict[str, object]]:
        if "pageNumber=1" in path:
            return 200, {"status": 1, "data": make_items(2000, 100)}
        return 200, {"status": 1, "data": make_items(2100, 1)}

    smsir.routes["/v1/send/live"] = live_pages
    smsir.routes["/v1/send/archive"] = archive_pages

    with travel(NOW, tick=False):
        assert sms_status.poll() is True

    assert SmsAttempt.objects.filter(message_id__gte=1000, message_id__lt=2000).count() == 101
    assert SmsAttempt.objects.filter(message_id__gte=2000).count() == 101


def test_rate_limited_archive_respects_throttle_on_next_poll_and_manual_refresh(smsir):
    with travel(NOW, tick=False):
        assert sms_status.poll() is True

    smsir.calls.clear()
    smsir.routes["/v1/send/archive"] = (429, {"status": 20, "message": "rate limit"})
    with travel(NOW + timedelta(minutes=16), tick=False):
        sms_status.poll()
    assert any(path.startswith("/v1/send/archive") for _, path, _ in smsir.calls)

    # Five minutes later (and on a subsequent call): still throttled after 429 attempt,
    # and poll() must not report full success while the archive remains failed.
    smsir.calls.clear()
    with travel(NOW + timedelta(minutes=21), tick=False):
        assert sms_status.poll() is False
    assert not any(path.startswith("/v1/send/archive") for _, path, _ in smsir.calls)

    # After 15 minutes from the 429 attempt, archive retries and succeeds.
    smsir.calls.clear()
    smsir.routes["/v1/send/archive"] = (200, {"status": 1, "data": []})
    with travel(NOW + timedelta(minutes=32), tick=False):
        assert sms_status.poll() is True
    assert any(path.startswith("/v1/send/archive") for _, path, _ in smsir.calls)


def test_delivery_state_choices_match_official_sms_ir_rest_api_codes():
    assert dict(SmsAttempt.DeliveryState.choices) == {
        1: "رسیده به گوشی",
        2: "نرسیده به گوشی",
        3: "در صف مخابرات",
        4: "نرسیده به مخابرات",
        5: "رسیده به مخابرات",
        6: "خطای ارسال",
        7: "لیست سیاه مخابرات",
    }


def test_archive_pagination_resumes_past_500_rows_across_runs(smsir):
    from urllib.parse import parse_qs, urlsplit

    base_ts = int(NOW.timestamp())
    seen_archive_queries: list[dict[str, list[str]]] = []

    def archive_pages(path: str) -> tuple[int, dict[str, object]]:
        qs = parse_qs(urlsplit(path).query)
        seen_archive_queries.append(qs)
        page = int(qs["pageNumber"][0])
        start = 5000 + (page - 1) * 100
        count = 100 if page <= 5 else (1 if page == 6 else 0)
        return (
            200,
            {
                "status": 1,
                "data": [
                    {
                        "messageId": start + i,
                        "mobile": 9123456789,
                        "sendDateTime": base_ts - (page * 100 + i),
                        "deliveryState": 1,
                        "cost": 1.0,
                    }
                    for i in range(count)
                ],
            },
        )

    smsir.routes["/v1/send/archive"] = archive_pages

    # Run 1 reads pages 1..5 (500 rows) and records resume cursor at page 6.
    with travel(NOW, tick=False):
        assert sms_status.poll() is False
    assert SmsAttempt.objects.filter(message_id__gte=5000).count() == 500
    assert [int(q["pageNumber"][0]) for q in seen_archive_queries] == [1, 2, 3, 4, 5]
    first_window = (seen_archive_queries[0]["FromDate"][0], seen_archive_queries[0]["ToDate"][0])

    # Run 2 inside 15-min cooldown skips archive and does not falsely return True.
    seen_archive_queries.clear()
    with travel(NOW + timedelta(minutes=5), tick=False):
        assert sms_status.poll() is False
    assert seen_archive_queries == []

    # Run 3 past cooldown resumes at page 6 in the exact same window and imports row #501.
    with travel(NOW + timedelta(minutes=16), tick=False):
        assert sms_status.poll() is True
    assert [int(q["pageNumber"][0]) for q in seen_archive_queries] == [6]
    assert (
        seen_archive_queries[0]["FromDate"][0],
        seen_archive_queries[0]["ToDate"][0],
    ) == first_window
    assert SmsAttempt.objects.filter(message_id__gte=5000).count() == 501


@pytest.mark.django_db(transaction=True)
def test_overlapping_polls_claim_archive_before_calling_provider(smsir):
    import threading

    archive_calls = 0
    archive_entered = threading.Event()
    allow_archive_return = threading.Event()

    def slow_archive(path: str) -> tuple[int, dict[str, object]]:
        nonlocal archive_calls
        archive_calls += 1
        archive_entered.set()
        allow_archive_return.wait(timeout=5)
        return 200, {"status": 1, "data": []}

    smsir.routes["/v1/send/archive"] = slow_archive
    results: list[bool] = []

    def worker() -> None:
        from django.db import connections

        try:
            results.append(sms_status.poll())
        finally:
            connections.close_all()

    with travel(NOW, tick=False):
        t1 = threading.Thread(target=worker)
        t1.start()
        assert archive_entered.wait(timeout=5)
        # Second poll starts while the first poll's archive HTTP request is still in-flight.
        t2 = threading.Thread(target=worker)
        t2.start()
        t2.join(timeout=5)
        assert not t2.is_alive()
        allow_archive_return.set()
        t1.join(timeout=5)
        assert not t1.is_alive()
        state = sms_log.usage()

    assert archive_calls == 1
    assert state["report_error"] == ""
    assert state["archive_synced_at"] is not None
