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
        self.sock = None

    def connect(self) -> None:
        pass

    def request(self, method: str, path: str, body: None, headers: dict[str, str]) -> None:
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


def test_archive_window_freezes_at_prior_tehran_day_and_survives_midnight_resume(smsir):
    from datetime import time
    from urllib.parse import parse_qs, urlsplit
    from zoneinfo import ZoneInfo

    tehran = ZoneInfo("Asia/Tehran")
    pre_midnight = datetime(2026, 12, 14, 23, 55, tzinfo=tehran)
    post_midnight = datetime(2026, 12, 15, 0, 11, tzinfo=tehran)
    next_cycle = datetime(2026, 12, 15, 0, 27, tzinfo=tehran)
    dec13_end = datetime(2026, 12, 13, 23, 59, 59, tzinfo=tehran)
    dec14_end = datetime(2026, 12, 14, 23, 59, 59, tzinfo=tehran)

    # 505 rows from Dec 13 plus 10 rows from Dec 14 that only enter archive after midnight.
    dec13_rows = [
        {
            "messageId": 60_000 + i,
            "mobile": 9123456789,
            "sendDateTime": int((dec13_end - timedelta(seconds=i)).timestamp()),
            "deliveryState": 1,
            "cost": 1.0,
        }
        for i in range(505)
    ]
    dec14_rows = [
        {
            "messageId": 70_000 + i,
            "mobile": 9123456789,
            "sendDateTime": int((dec14_end - timedelta(minutes=i + 1)).timestamp()),
            "deliveryState": 1,
            "cost": 1.0,
        }
        for i in range(10)
    ]
    all_rows = sorted(dec14_rows + dec13_rows, key=lambda r: r["sendDateTime"], reverse=True)
    current_clock = [pre_midnight]
    seen_archive_queries: list[dict[str, list[str]]] = []

    def archive_pages(path: str) -> tuple[int, dict[str, object]]:
        qs = parse_qs(urlsplit(path).query)
        seen_archive_queries.append(qs)
        from_ts = int(qs["FromDate"][0])
        to_ts = int(qs["ToDate"][0])
        page = int(qs["pageNumber"][0])
        size = int(qs["pageSize"][0])
        # Provider archive exposes only days strictly before the current Tehran day.
        provider_cutoff = int(
            datetime.combine(current_clock[0].date(), time.min, tehran).timestamp()
        )
        eligible = [
            row
            for row in all_rows
            if from_ts <= row["sendDateTime"] <= to_ts and row["sendDateTime"] < provider_cutoff
        ]
        start_idx = (page - 1) * size
        return 200, {"status": 1, "data": eligible[start_idx : start_idx + size]}

    smsir.routes["/v1/send/archive"] = archive_pages

    # Run 1 before Tehran midnight reads pages 1..5 in the frozen prior-day window.
    with travel(pre_midnight, tick=False):
        assert sms_status.poll() is False
    assert int(seen_archive_queries[0]["ToDate"][0]) == int(dec13_end.timestamp())
    assert [int(q["pageNumber"][0]) for q in seen_archive_queries] == [1, 2, 3, 4, 5]
    assert SmsAttempt.objects.filter(message_id__gte=60_000, message_id__lt=70_000).count() == 500

    # Run 2 at 00:11 Tehran (24h11m after dec13_end, only 16m after window open) resumes page 6
    # without Dec 14 rows shifting the set, so all 505 Dec 13 rows are imported.
    seen_archive_queries.clear()
    current_clock[0] = post_midnight
    with travel(post_midnight, tick=False):
        assert sms_status.poll() is True
    assert [int(q["pageNumber"][0]) for q in seen_archive_queries] == [6]
    assert int(seen_archive_queries[0]["ToDate"][0]) == int(dec13_end.timestamp())
    assert SmsAttempt.objects.filter(message_id__gte=60_000, message_id__lt=70_000).count() == 505

    # Next fresh archive cycle after completion opens the new prior-day window through Dec 14
    # (515 eligible rows: 10 from Dec 14 + 505 from Dec 13, so page 1..5 imports Dec 14 and
    # pauses at page 6, then the follow-up run completes).
    seen_archive_queries.clear()
    current_clock[0] = next_cycle
    with travel(next_cycle, tick=False):
        assert sms_status.poll() is False
    assert int(seen_archive_queries[0]["ToDate"][0]) == int(dec14_end.timestamp())
    assert SmsAttempt.objects.filter(message_id__gte=70_000).count() == 10

    seen_archive_queries.clear()
    after_next = next_cycle + timedelta(minutes=16)
    current_clock[0] = after_next
    with travel(after_next, tick=False):
        assert sms_status.poll() is True
    assert [int(q["pageNumber"][0]) for q in seen_archive_queries] == [6]

    # A cursor whose window was opened >= 24 hours ago expires and restarts at page 1.
    stale_open = after_next + timedelta(minutes=16)
    SmsCreditReading.objects.create(
        started_at=stale_open,
        read_at=stale_open,
        credit=Decimal("385.00"),
        outcome=SmsCreditReading.Outcome.READ,
        live_outcome=SmsCreditReading.Outcome.READ,
        live_synced_at=stale_open,
        archive_outcome=SmsCreditReading.Outcome.FAILED,
        archive_attempted_at=stale_open,
        archive_next_page=6,
        archive_window_from=int((dec13_end - timedelta(days=30)).timestamp()),
        archive_window_to=int(dec13_end.timestamp()),
        archive_window_opened_at=stale_open,
    )
    seen_archive_queries.clear()
    after_24h = stale_open + timedelta(hours=24, minutes=1)
    current_clock[0] = after_24h
    with travel(after_24h, tick=False):
        sms_status.poll()
    assert [int(q["pageNumber"][0]) for q in seen_archive_queries] == [1, 2, 3, 4, 5]


def test_archive_5000_row_boundary_completes_without_restarting_and_flags_overflow(smsir):
    from urllib.parse import parse_qs, urlsplit

    from_ts, to_ts = sms_status._archive_window_bounds(NOW)
    seen_pages: list[int] = []
    page51_count = [0]

    def archive_pages(path: str) -> tuple[int, dict[str, object]]:
        qs = parse_qs(urlsplit(path).query)
        page = int(qs["pageNumber"][0])
        seen_pages.append(page)
        count = 100 if page <= 50 else (page51_count[0] if page == 51 else 0)
        start = 80_000 + (page - 1) * 100
        return (
            200,
            {
                "status": 1,
                "data": [
                    {
                        "messageId": start + i,
                        "mobile": 9123456789,
                        "sendDateTime": to_ts - (page * 100 + i),
                        "deliveryState": 1,
                        "cost": 1.0,
                    }
                    for i in range(count)
                ],
            },
        )

    smsir.routes["/v1/send/archive"] = archive_pages

    # Case 1: Exactly 5,000 rows (page 50 full, page 51 empty).
    SmsCreditReading.objects.create(
        started_at=NOW - timedelta(minutes=20),
        read_at=NOW - timedelta(minutes=20),
        credit=Decimal("385.00"),
        outcome=SmsCreditReading.Outcome.READ,
        live_outcome=SmsCreditReading.Outcome.READ,
        live_synced_at=NOW - timedelta(minutes=20),
        archive_outcome=SmsCreditReading.Outcome.FAILED,
        archive_attempted_at=NOW - timedelta(minutes=20),
        archive_next_page=46,
        archive_window_from=from_ts,
        archive_window_to=to_ts,
        archive_window_opened_at=NOW - timedelta(hours=2),
    )
    with travel(NOW, tick=False):
        assert sms_status.poll() is False
    assert seen_pages == [46, 47, 48, 49, 50]
    after_50 = SmsCreditReading.objects.order_by("-started_at", "-id").first()
    assert after_50 is not None and after_50.archive_next_page == 51

    # Next poll checks page 51 ONLY, sees 0 rows, and completes instead of restarting at page 1.
    seen_pages.clear()
    with travel(NOW + timedelta(minutes=16), tick=False):
        assert sms_status.poll() is True
    assert seen_pages == [51]
    done = SmsCreditReading.objects.order_by("-started_at", "-id").first()
    assert done is not None
    assert done.archive_outcome == SmsCreditReading.Outcome.READ
    assert done.archive_next_page is None

    # Case 2: Resuming at page 49 with > 5,000 rows stops at page 51 (never asks for 52/53)
    # and records a terminal partial outcome with cleared cursor.
    page51_count[0] = 1
    seen_pages.clear()
    SmsCreditReading.objects.create(
        started_at=NOW + timedelta(minutes=32),
        read_at=NOW + timedelta(minutes=32),
        credit=Decimal("385.00"),
        outcome=SmsCreditReading.Outcome.READ,
        live_outcome=SmsCreditReading.Outcome.READ,
        live_synced_at=NOW + timedelta(minutes=32),
        archive_outcome=SmsCreditReading.Outcome.FAILED,
        archive_attempted_at=NOW + timedelta(minutes=32),
        archive_next_page=49,
        archive_window_from=from_ts,
        archive_window_to=to_ts,
        archive_window_opened_at=NOW,
    )
    with travel(NOW + timedelta(minutes=48), tick=False):
        assert sms_status.poll() is False
        state = sms_log.usage()
    assert seen_pages == [49, 50, 51]
    overflow = SmsCreditReading.objects.order_by("-started_at", "-id").first()
    assert overflow is not None
    assert overflow.archive_outcome == "partial"
    assert overflow.archive_next_page is None
    assert state["report_error"] == "archive_partial"

    # Case 3: HTTP 429 on page 51 completion check retains cursor 51 for retry.
    seen_pages.clear()
    SmsCreditReading.objects.create(
        started_at=NOW + timedelta(minutes=64),
        read_at=NOW + timedelta(minutes=64),
        credit=Decimal("385.00"),
        outcome=SmsCreditReading.Outcome.READ,
        live_outcome=SmsCreditReading.Outcome.READ,
        live_synced_at=NOW + timedelta(minutes=64),
        archive_outcome=SmsCreditReading.Outcome.FAILED,
        archive_attempted_at=NOW + timedelta(minutes=64),
        archive_next_page=51,
        archive_window_from=from_ts,
        archive_window_to=to_ts,
        archive_window_opened_at=NOW,
    )
    smsir.routes["/v1/send/archive"] = (429, {"status": 20, "message": "rate limit"})
    with travel(NOW + timedelta(minutes=80), tick=False):
        assert sms_status.poll() is False
    retried = SmsCreditReading.objects.order_by("-started_at", "-id").first()
    assert retried is not None
    assert retried.archive_outcome == SmsCreditReading.Outcome.FAILED
    assert retried.archive_next_page == 51


def test_archive_rate_limit_on_page_2_records_failed_while_retaining_cursor_distinct_from_paused(
    smsir,
):
    from urllib.parse import parse_qs, urlsplit

    _, to_ts = sms_status._archive_window_bounds(NOW)
    seen_pages: list[int] = []
    fail_page2 = [True]

    def archive_pages(path: str) -> tuple[int, dict[str, object]]:
        page = int(parse_qs(urlsplit(path).query)["pageNumber"][0])
        seen_pages.append(page)
        if page == 2 and fail_page2[0]:
            return 429, {"status": 20, "message": "rate limit"}
        count = 100 if page == 1 else (3 if page == 2 else 0)
        start = 90_000 + (page - 1) * 100
        return (
            200,
            {
                "status": 1,
                "data": [
                    {
                        "messageId": start + i,
                        "mobile": 9123456789,
                        "sendDateTime": to_ts - (page * 100 + i),
                        "deliveryState": 1,
                        "cost": 1.0,
                    }
                    for i in range(count)
                ],
            },
        )

    smsir.routes["/v1/send/archive"] = archive_pages

    # Run 1 imports page 1 and hits 429 on page 2: outcome is FAILED, cursor retained at page 2.
    with travel(NOW, tick=False):
        assert sms_status.poll() is False
        state = sms_log.usage()
    reading = SmsCreditReading.objects.order_by("-started_at", "-id").first()
    assert reading is not None
    assert reading.archive_outcome == SmsCreditReading.ArchiveOutcome.FAILED
    assert reading.archive_next_page == 2
    assert state["archive_outcome"] == SmsCreditReading.ArchiveOutcome.FAILED
    assert state["archive_in_cooldown"] is True
    assert state["report_error"] == "archive_failed"
    assert SmsAttempt.objects.filter(message_id__gte=90_000).count() == 100

    # After cooldown, poll resumes at page 2 and completes.
    seen_pages.clear()
    fail_page2[0] = False
    with travel(NOW + timedelta(minutes=16), tick=False):
        assert sms_status.poll() is True
    assert seen_pages == [2]
    assert SmsAttempt.objects.filter(message_id__gte=90_000).count() == 103

    # Distinct nearby case: normal 5-page batch limit records PAUSED (not FAILED) with cursor 6.
    seen_pages.clear()
    smsir.routes["/v1/send/archive"] = lambda path: (
        200,
        {
            "status": 1,
            "data": [
                {
                    "messageId": 95_000
                    + (int(parse_qs(urlsplit(path).query)["pageNumber"][0]) - 1) * 100
                    + i,
                    "mobile": 9123456789,
                    "sendDateTime": to_ts - i,
                    "deliveryState": 1,
                    "cost": 1.0,
                }
                for i in range(100)
            ],
        },
    )
    with travel(NOW + timedelta(minutes=32), tick=False):
        assert sms_status.poll() is False
        paused_state = sms_log.usage()
    paused = SmsCreditReading.objects.order_by("-started_at", "-id").first()
    assert paused is not None
    assert paused.archive_outcome == SmsCreditReading.ArchiveOutcome.PAUSED
    assert paused.archive_next_page == 6
    assert paused_state["archive_outcome"] == SmsCreditReading.ArchiveOutcome.PAUSED
    assert paused_state["report_error"] != "archive_failed"


def test_migration_0013_reverse_normalizes_partial_and_paused_before_narrowing():
    import importlib

    from django.apps import apps as django_apps

    mig = importlib.import_module("apps.core.migrations.0013_sms_archive_outcome_rollback")
    for idx, outcome in enumerate(
        [
            SmsCreditReading.ArchiveOutcome.READ,
            SmsCreditReading.ArchiveOutcome.PAUSED,
            SmsCreditReading.ArchiveOutcome.PARTIAL,
            SmsCreditReading.ArchiveOutcome.FAILED,
            "",
        ]
    ):
        SmsCreditReading.objects.create(
            started_at=NOW + timedelta(seconds=idx),
            read_at=NOW + timedelta(seconds=idx),
            credit=Decimal("385.00"),
            outcome=SmsCreditReading.Outcome.READ,
            archive_outcome=outcome,
        )

    mig.normalize_archive_outcomes(django_apps, None)

    outcomes = list(
        SmsCreditReading.objects.order_by("started_at").values_list("archive_outcome", flat=True)
    )
    assert outcomes == ["read", "failed", "failed", "failed", ""]


def test_legacy_0010_cursor_without_window_opened_at_restarts_from_page_1_with_complete_day_bounds(
    smsir,
):
    from datetime import time
    from urllib.parse import parse_qs, urlsplit
    from zoneinfo import ZoneInfo

    tehran = ZoneInfo("Asia/Tehran")
    pre_midnight = datetime(2026, 12, 14, 23, 55, tzinfo=tehran)
    post_midnight = datetime(2026, 12, 15, 0, 11, tzinfo=tehran)
    dec13_end = datetime(2026, 12, 13, 23, 59, 59, tzinfo=tehran)
    dec14_end = datetime(2026, 12, 14, 23, 59, 59, tzinfo=tehran)

    # Seed a legacy 0010 cursor: ToDate frozen at pre_midnight, archive_window_opened_at is NULL.
    SmsCreditReading.objects.create(
        started_at=pre_midnight,
        read_at=pre_midnight,
        credit=Decimal("385.00"),
        outcome=SmsCreditReading.Outcome.READ,
        live_outcome=SmsCreditReading.Outcome.READ,
        live_synced_at=pre_midnight,
        archive_outcome=SmsCreditReading.ArchiveOutcome.FAILED,
        archive_attempted_at=pre_midnight,
        archive_next_page=6,
        archive_window_from=int((pre_midnight - timedelta(days=30)).timestamp()),
        archive_window_to=int(pre_midnight.timestamp()),
        archive_window_opened_at=None,
    )

    # 505 Dec 13 rows + 10 Dec 14 rows that became archive-eligible at midnight.
    dec13_rows = [
        {
            "messageId": 61_000 + i,
            "mobile": 9123456789,
            "sendDateTime": int((dec13_end - timedelta(seconds=i)).timestamp()),
            "deliveryState": 1,
            "cost": 1.0,
        }
        for i in range(505)
    ]
    dec14_rows = [
        {
            "messageId": 62_000 + i,
            "mobile": 9123456789,
            "sendDateTime": int((dec14_end - timedelta(minutes=i + 1)).timestamp()),
            "deliveryState": 1,
            "cost": 1.0,
        }
        for i in range(10)
    ]
    all_rows = sorted(dec14_rows + dec13_rows, key=lambda r: r["sendDateTime"], reverse=True)
    seen_queries: list[dict[str, list[str]]] = []

    def archive_pages(path: str) -> tuple[int, dict[str, object]]:
        qs = parse_qs(urlsplit(path).query)
        seen_queries.append(qs)
        from_ts = int(qs["FromDate"][0])
        to_ts = int(qs["ToDate"][0])
        page = int(qs["pageNumber"][0])
        size = int(qs["pageSize"][0])
        cutoff = int(datetime.combine(post_midnight.date(), time.min, tehran).timestamp())
        eligible = [
            row
            for row in all_rows
            if from_ts <= row["sendDateTime"] <= to_ts and row["sendDateTime"] < cutoff
        ]
        start_idx = (page - 1) * size
        return 200, {"status": 1, "data": eligible[start_idx : start_idx + size]}

    smsir.routes["/v1/send/archive"] = archive_pages

    # Upgraded worker ignores the legacy 0010 cursor and starts cleanly at page 1 through Dec 14.
    with travel(post_midnight, tick=False):
        assert sms_status.poll() is False
    assert [int(q["pageNumber"][0]) for q in seen_queries] == [1, 2, 3, 4, 5]
    assert int(seen_queries[0]["ToDate"][0]) == int(dec14_end.timestamp())

    # Next batch completes page 6 with all 515 eligible rows imported (zero skipped).
    seen_queries.clear()
    with travel(post_midnight + timedelta(minutes=16), tick=False):
        assert sms_status.poll() is True
    assert [int(q["pageNumber"][0]) for q in seen_queries] == [6]
    assert SmsAttempt.objects.filter(message_id__gte=61_000, message_id__lt=63_000).count() == 515


def test_partial_overflow_stays_terminal_for_same_window_until_next_tehran_day(smsir):
    from urllib.parse import parse_qs, urlsplit
    from zoneinfo import ZoneInfo

    tehran = ZoneInfo("Asia/Tehran")
    day1 = datetime(2026, 12, 14, 10, 0, tzinfo=tehran)
    day1_later = day1 + timedelta(minutes=20)
    day1_much_later = day1 + timedelta(hours=2)
    day2 = datetime(2026, 12, 15, 0, 15, tzinfo=tehran)

    from_ts, to_ts = sms_status._archive_window_bounds(day1)
    seen_archive_queries: list[dict[str, list[str]]] = []

    def archive_pages(path: str) -> tuple[int, dict[str, object]]:
        qs = parse_qs(urlsplit(path).query)
        seen_archive_queries.append(qs)
        page = int(qs["pageNumber"][0])
        if int(qs["ToDate"][0]) == to_ts:
            count = 100 if page <= 50 else 1
        else:
            count = 2 if page == 1 else 0
        return (
            200,
            {
                "status": 1,
                "data": [
                    {
                        "messageId": 99_000 + page * 100 + i,
                        "mobile": 9123456789,
                        "sendDateTime": int(qs["ToDate"][0]) - i,
                        "deliveryState": 1,
                        "cost": 1.0,
                    }
                    for i in range(count)
                ],
            },
        )

    smsir.routes["/v1/send/archive"] = archive_pages

    # Seed cursor at page 51 for day1's window; poll hits overflow and records terminal PARTIAL.
    SmsCreditReading.objects.create(
        started_at=day1 - timedelta(minutes=20),
        read_at=day1 - timedelta(minutes=20),
        credit=Decimal("385.00"),
        outcome=SmsCreditReading.Outcome.READ,
        live_outcome=SmsCreditReading.Outcome.READ,
        live_synced_at=day1 - timedelta(minutes=20),
        archive_outcome=SmsCreditReading.ArchiveOutcome.PAUSED,
        archive_attempted_at=day1 - timedelta(minutes=20),
        archive_next_page=51,
        archive_window_from=from_ts,
        archive_window_to=to_ts,
        archive_window_opened_at=day1 - timedelta(hours=2),
    )
    with travel(day1, tick=False):
        assert sms_status.poll() is False
        state1 = sms_log.usage()
    assert [int(q["pageNumber"][0]) for q in seen_archive_queries] == [51]
    assert state1["archive_outcome"] == SmsCreditReading.ArchiveOutcome.PARTIAL
    assert state1["report_error"] == "archive_partial"
    partial_row = SmsCreditReading.objects.order_by("-started_at", "-id").first()
    assert partial_row is not None
    assert partial_row.archive_window_from == from_ts
    assert partial_row.archive_window_to == to_ts
    assert partial_row.archive_next_page is None

    # 20 minutes later and 2 hours later on the SAME Tehran day: skip archive completely
    # (no restart at page 1!) and preserve the partial overflow warning.
    for later in (day1_later, day1_much_later):
        seen_archive_queries.clear()
        with travel(later, tick=False):
            assert sms_status.poll() is False
            state_later = sms_log.usage()
        assert seen_archive_queries == []
        assert state_later["archive_outcome"] == SmsCreditReading.ArchiveOutcome.PARTIAL
        assert state_later["report_error"] == "archive_partial"

    # After Tehran midnight, the window advances: worker polls page 1 of the NEW window cleanly.
    seen_archive_queries.clear()
    new_from, new_to = sms_status._archive_window_bounds(day2)
    assert (new_from, new_to) != (from_ts, to_ts)
    with travel(day2, tick=False):
        assert sms_status.poll() is True
        state2 = sms_log.usage()
    assert [int(q["pageNumber"][0]) for q in seen_archive_queries] == [1]
    assert int(seen_archive_queries[0]["ToDate"][0]) == new_to
    assert state2["archive_outcome"] == SmsCreditReading.ArchiveOutcome.READ
    assert state2["report_error"] == ""
