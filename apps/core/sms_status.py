"""Poll SMS.ir credit and delivery reports without ever storing message text or mobiles."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from http.client import HTTPException, HTTPSConnection
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from apps.core import sms_log
from apps.core.models import SmsAttempt, SmsCreditReading

logger = logging.getLogger(__name__)
HOST = "api.sms.ir"
TIMEOUT = 10
MAX_RESPONSE_BYTES = 524_288
PAGE_SIZE = 100
MAX_LIVE_PAGES = 10
MAX_ARCHIVE_PAGES = 5
MAX_ARCHIVE_TOTAL_PAGES = 50
ARCHIVE_SYNC_INTERVAL = timedelta(minutes=15)
ARCHIVE_WINDOW = timedelta(days=30)
ARCHIVE_CURSOR_MAX_AGE = timedelta(hours=24)
ARCHIVE_CLAIM_LOCK_ID = 0x534D5341
TEHRAN = ZoneInfo("Asia/Tehran")
VALID_DELIVERY_STATES = frozenset(choice.value for choice in SmsAttempt.DeliveryState)
MAX_CREDIT = Decimal("1000000000")
MAX_COST = Decimal("999999.99")


def _get_json(path: str, key: str) -> tuple[int, Any]:
    connection = HTTPSConnection(HOST, timeout=TIMEOUT)
    try:
        connection.request(
            "GET",
            path,
            headers={"X-API-KEY": key, "Accept": "application/json"},
        )
        response = connection.getresponse()
        raw = response.read(MAX_RESPONSE_BYTES)
        status = response.status
    finally:
        connection.close()
    return status, json.loads(raw)


def _parse_decimal(value: Any, *, ceiling: Decimal) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return None
    if not parsed.is_finite() or parsed < 0 or parsed > ceiling:
        return None
    return parsed.quantize(Decimal("0.01"))


def _parse_unix_timestamp(value: Any) -> datetime | None:
    if type(value) is not int or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except OSError, OverflowError, ValueError:
        return None


def _fetch_credit(key: str) -> Decimal:
    http_status, payload = _get_json("/v1/credit", key)
    if http_status != 200 or not isinstance(payload, dict) or payload.get("status") != 1:
        raise ValueError("Invalid SMS.ir credit response")
    credit = _parse_decimal(payload.get("data"), ceiling=MAX_CREDIT)
    if credit is None:
        raise ValueError("Invalid SMS.ir credit value")
    return credit


def _extract_safe_row(item: Any) -> dict[str, Any] | None:
    """Allow-list metadata fields only; messageText and raw mobile never leave this function."""
    if not isinstance(item, dict):
        return None
    message_id = item.get("messageId")
    if type(message_id) is not int or message_id <= 0:
        return None
    send_at = _parse_unix_timestamp(item.get("sendDateTime"))
    if send_at is None:
        return None
    raw_state = item.get("deliveryState")
    delivery_state = (
        raw_state if type(raw_state) is int and raw_state in VALID_DELIVERY_STATES else None
    )
    return {
        "message_id": message_id,
        "recipient_hash": sms_log.phone_fingerprint(item.get("mobile")),
        "send_at": send_at,
        "delivery_at": _parse_unix_timestamp(item.get("deliveryDateTime")),
        "delivery_state": delivery_state,
        "cost": _parse_decimal(item.get("cost"), ceiling=MAX_COST),
    }


def _fetch_report_page(path: str, key: str) -> tuple[list[dict[str, Any]] | None, int]:
    """Fetch one report page. Returns (parsed_rows, raw_count) or (None, 0) on error/429."""
    try:
        http_status, payload = _get_json(path, key)
    except OSError, HTTPException, ValueError, TypeError, KeyError, OverflowError:
        logger.warning("SMS.ir report read failed")
        return None, 0
    if http_status == 429:
        return None, 0
    if http_status != 200 or not isinstance(payload, dict) or payload.get("status") != 1:
        logger.warning("SMS.ir report returned HTTP %s", http_status)
        return None, 0
    items = payload.get("data")
    if not isinstance(items, list):
        return None, 0
    rows = []
    for item in items:
        parsed = _extract_safe_row(item)
        if parsed is not None:
            rows.append(parsed)
    return rows, len(items)


def _fetch_paginated_report(
    base_path: str,
    key: str,
    *,
    start_page: int = 1,
    max_pages: int,
    max_total_pages: int | None = None,
) -> tuple[list[dict[str, Any]], str, int | None]:
    """Read bounded pages of 100 items, returning `(rows, state, next_page)`.

    `state` is `"complete"`, `"paused"`, `"partial"`, or `"failed"`. When
    `max_total_pages` is set, page `max_total_pages + 1` is a final completion
    check: empty confirms completion, while any row reports `"partial"`.
    """
    sep = "&" if "?" in base_path else "?"
    collected: list[dict[str, Any]] = []
    end_page = start_page + max_pages - 1
    if max_total_pages is not None:
        end_page = min(end_page, max_total_pages + 1)
    for page in range(start_page, end_page + 1):
        path = f"{base_path}{sep}pageSize={PAGE_SIZE}&pageNumber={page}"
        rows, raw_count = _fetch_report_page(path, key)
        if rows is None:
            return collected, "failed", page
        if max_total_pages is not None and page > max_total_pages:
            if raw_count == 0:
                return collected, "complete", None
            return collected, "partial", None
        collected.extend(rows)
        if raw_count < PAGE_SIZE:
            return collected, "complete", None
    return collected, "paused", end_page + 1


def _upsert_provider_rows(rows: list[dict[str, Any]]) -> None:
    by_id = {row["message_id"]: row for row in rows}
    if not by_id:
        return
    existing = {
        row.message_id: row
        for row in SmsAttempt.objects.filter(message_id__in=by_id.keys())
        if row.message_id is not None
    }
    to_update: list[SmsAttempt] = []
    to_create: list[SmsAttempt] = []
    for message_id, row in by_id.items():
        attempt = existing.get(message_id)
        if attempt is not None:
            changed = False
            if (
                row["delivery_state"] is not None
                and attempt.delivery_state != row["delivery_state"]
            ):
                attempt.delivery_state = row["delivery_state"]
                changed = True
            if row["delivery_at"] is not None and attempt.delivery_at != row["delivery_at"]:
                attempt.delivery_at = row["delivery_at"]
                changed = True
            if row["cost"] is not None and attempt.cost != row["cost"]:
                attempt.cost = row["cost"]
                changed = True
            if not attempt.recipient_hash and row["recipient_hash"]:
                attempt.recipient_hash = row["recipient_hash"]
                changed = True
            if changed:
                to_update.append(attempt)
        else:
            to_create.append(
                SmsAttempt(
                    kind=SmsAttempt.Kind.PROVIDER_SYNC,
                    mode=SmsAttempt.Mode.UNKNOWN,
                    recipient_hash=row["recipient_hash"],
                    created_at=row["send_at"],
                    completed_at=row["send_at"],
                    status=SmsAttempt.Status.ACCEPTED,
                    http_status=200,
                    provider_status=1,
                    message_id=message_id,
                    delivery_state=row["delivery_state"],
                    delivery_at=row["delivery_at"],
                    cost=row["cost"],
                )
            )
    if to_update:
        SmsAttempt.objects.bulk_update(
            to_update, ["delivery_state", "delivery_at", "cost", "recipient_hash"]
        )
    if to_create:
        SmsAttempt.objects.bulk_create(to_create, ignore_conflicts=True)


def _save_report_rows(rows: list[dict[str, Any]]) -> bool:
    if not rows:
        return True
    try:
        _upsert_provider_rows(rows)
        return True
    except Exception as error:  # noqa: BLE001 — preserve the credit reading even if upsert fails
        logger.warning("SMS.ir report save failed: %s", type(error).__name__)
        return False


def _archive_window_bounds(now: datetime) -> tuple[int, int]:
    """Return `(FromDate, ToDate)` covering 30 complete Tehran days before today."""
    today = timezone.localtime(now, TEHRAN).date()
    today_start = datetime.combine(today, time.min, TEHRAN)
    window_start = datetime.combine(today - ARCHIVE_WINDOW, time.min, TEHRAN)
    window_end = today_start - timedelta(seconds=1)
    return int(window_start.timestamp()), int(window_end.timestamp())


def _claim_poll_reading(
    *,
    started: datetime,
    credit: Decimal,
    live_outcome: str,
    live_ok: bool,
) -> tuple[SmsCreditReading, bool, int, int, datetime, int, bool]:
    """Persist the credit + live result and atomically claim the archive window before calling SMS.ir."""
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [ARCHIVE_CLAIM_LOCK_ID])
        last_live = (
            SmsCreditReading.objects.filter(live_synced_at__isnull=False)
            .order_by("-live_synced_at", "-id")
            .values_list("live_synced_at", flat=True)
            .first()
        )
        last_archive_synced = (
            SmsCreditReading.objects.filter(archive_synced_at__isnull=False)
            .order_by("-archive_synced_at", "-id")
            .values_list("archive_synced_at", flat=True)
            .first()
        )
        latest_attempt = (
            SmsCreditReading.objects.filter(archive_attempted_at__isnull=False)
            .order_by("-archive_attempted_at", "-id")
            .first()
        )
        last_attempt = (
            latest_attempt.archive_attempted_at if latest_attempt else None
        ) or last_archive_synced
        should_sync_archive = (
            last_attempt is None or (started - last_attempt) >= ARCHIVE_SYNC_INTERVAL
        )

        from_ts, to_ts = _archive_window_bounds(started)
        window_opened_at = started
        start_page = 1
        if should_sync_archive and latest_attempt is not None:
            resume_page = latest_attempt.archive_next_page
            resume_from = latest_attempt.archive_window_from
            resume_to = latest_attempt.archive_window_to
            resume_opened_at = (
                latest_attempt.archive_window_opened_at or latest_attempt.archive_attempted_at
            )
            if (
                resume_page is not None
                and 2 <= resume_page <= MAX_ARCHIVE_TOTAL_PAGES + 1
                and resume_from is not None
                and resume_to is not None
                and resume_opened_at is not None
                and timedelta(0) <= (started - resume_opened_at) < ARCHIVE_CURSOR_MAX_AGE
            ):
                from_ts, to_ts, start_page = resume_from, resume_to, resume_page
                window_opened_at = resume_opened_at

        reading = SmsCreditReading.objects.create(
            started_at=started,
            read_at=timezone.now(),
            credit=credit,
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=live_outcome,
            live_synced_at=timezone.now() if live_ok else last_live,
            archive_outcome="",
            archive_synced_at=last_archive_synced,
            archive_attempted_at=started if should_sync_archive else None,
            archive_next_page=start_page if should_sync_archive else None,
            archive_window_from=from_ts if should_sync_archive else None,
            archive_window_to=to_ts if should_sync_archive else None,
            archive_window_opened_at=window_opened_at if should_sync_archive else None,
        )
        archive_healthy_when_skipped = (
            latest_attempt is not None
            and latest_attempt.archive_outcome == SmsCreditReading.Outcome.READ
            and latest_attempt.archive_next_page is None
        ) or (latest_attempt is None and last_archive_synced is not None)
        return (
            reading,
            should_sync_archive,
            from_ts,
            to_ts,
            window_opened_at,
            start_page,
            archive_healthy_when_skipped,
        )


def poll() -> bool:
    """Poll SMS.ir credit, today's live delivery report, and throttled 30-day archive.

    Returns True only when credit, live report, and archive are all complete and
    healthy; credit is stored whenever `/v1/credit` succeeds so credit visibility
    survives report outages or HTTP 429 archive throttling.
    """
    if not sms_log.provider_enabled():
        return False
    key = settings.SMS_IR_API_KEY
    started = timezone.now()
    try:
        credit = _fetch_credit(key)
    except OSError, HTTPException, ValueError, TypeError, KeyError, OverflowError:
        logger.warning("SMS.ir credit read failed")
        SmsCreditReading.objects.create(
            started_at=started, read_at=timezone.now(), outcome=SmsCreditReading.Outcome.FAILED
        )
        return False

    live_rows, live_state, _ = _fetch_paginated_report(
        "/v1/send/live", key, max_pages=MAX_LIVE_PAGES
    )
    live_saved_ok = _save_report_rows(live_rows)
    live_ok = live_state == "complete" and live_saved_ok
    live_outcome = SmsCreditReading.Outcome.READ if live_ok else SmsCreditReading.Outcome.FAILED

    (
        reading,
        should_sync_archive,
        from_ts,
        to_ts,
        window_opened_at,
        start_page,
        archive_healthy_when_skipped,
    ) = _claim_poll_reading(
        started=started, credit=credit, live_outcome=live_outcome, live_ok=live_ok
    )

    if not should_sync_archive:
        return live_ok and archive_healthy_when_skipped

    archive_ok = False
    archive_outcome = SmsCreditReading.ArchiveOutcome.FAILED
    archive_synced_at = reading.archive_synced_at
    next_cursor_page: int | None = start_page if start_page >= 2 else None
    next_window_from: int | None = from_ts if start_page >= 2 else None
    next_window_to: int | None = to_ts if start_page >= 2 else None
    next_window_opened_at: datetime | None = window_opened_at if start_page >= 2 else None
    try:
        archive_rows, archive_state, next_page = _fetch_paginated_report(
            f"/v1/send/archive?FromDate={from_ts}&ToDate={to_ts}",
            key,
            start_page=start_page,
            max_pages=MAX_ARCHIVE_PAGES,
            max_total_pages=MAX_ARCHIVE_TOTAL_PAGES,
        )
        archive_saved_ok = _save_report_rows(archive_rows)
        archive_ok = archive_state == "complete" and archive_saved_ok
        if archive_ok:
            archive_outcome = SmsCreditReading.ArchiveOutcome.READ
            archive_synced_at = timezone.now()
            next_cursor_page = None
            next_window_from = None
            next_window_to = None
            next_window_opened_at = None
        elif archive_state == "partial" and archive_saved_ok:
            archive_outcome = SmsCreditReading.ArchiveOutcome.PARTIAL
            next_cursor_page = None
            next_window_from = None
            next_window_to = None
            next_window_opened_at = None
        else:
            if archive_state == "paused" and archive_saved_ok:
                archive_outcome = SmsCreditReading.ArchiveOutcome.PAUSED
            else:
                archive_outcome = SmsCreditReading.ArchiveOutcome.FAILED
            candidate = next_page if archive_saved_ok else start_page
            if candidate is not None and candidate >= 2:
                next_cursor_page = candidate
                next_window_from = from_ts
                next_window_to = to_ts
                next_window_opened_at = window_opened_at
            else:
                next_cursor_page = None
                next_window_from = None
                next_window_to = None
                next_window_opened_at = None
    finally:
        SmsCreditReading.objects.filter(pk=reading.pk).update(
            read_at=timezone.now(),
            archive_outcome=archive_outcome,
            archive_synced_at=archive_synced_at,
            archive_next_page=next_cursor_page,
            archive_window_from=next_window_from,
            archive_window_to=next_window_to,
            archive_window_opened_at=next_window_opened_at,
        )
    return live_ok and archive_ok
