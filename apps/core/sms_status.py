"""Poll SMS.ir credit and delivery reports without ever storing message text or mobiles."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from http.client import HTTPException, HTTPSConnection
from typing import Any

from django.conf import settings
from django.utils import timezone

from apps.core import sms_log
from apps.core.models import SmsAttempt, SmsCreditReading

logger = logging.getLogger(__name__)
HOST = "api.sms.ir"
TIMEOUT = 10
MAX_RESPONSE_BYTES = 524_288
ARCHIVE_SYNC_INTERVAL = timedelta(minutes=15)
ARCHIVE_WINDOW = timedelta(days=30)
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


def _fetch_report(path: str, key: str) -> list[dict[str, Any]] | None:
    try:
        http_status, payload = _get_json(path, key)
    except OSError, HTTPException, ValueError, TypeError, KeyError, OverflowError:
        logger.warning("SMS.ir report read failed")
        return None
    if http_status == 429:
        return None
    if http_status != 200 or not isinstance(payload, dict) or payload.get("status") != 1:
        logger.warning("SMS.ir report returned HTTP %s", http_status)
        return None
    items = payload.get("data")
    if not isinstance(items, list):
        return None
    rows = []
    for item in items:
        parsed = _extract_safe_row(item)
        if parsed is not None:
            rows.append(parsed)
    return rows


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


def poll(*, force_archive: bool = False) -> bool:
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

    synced_rows: list[dict[str, Any]] = []
    live_rows = _fetch_report("/v1/send/live?pageSize=100&pageNumber=1", key)
    if live_rows:
        synced_rows.extend(live_rows)

    last_archive = (
        SmsCreditReading.objects.filter(archive_synced_at__isnull=False)
        .order_by("-started_at", "-id")
        .values_list("archive_synced_at", flat=True)
        .first()
    )
    archive_synced_at = last_archive
    should_sync_archive = (
        force_archive or last_archive is None or (started - last_archive) >= ARCHIVE_SYNC_INTERVAL
    )
    if should_sync_archive:
        from_ts = int((started - ARCHIVE_WINDOW).timestamp())
        to_ts = int(started.timestamp())
        archive_rows = _fetch_report(
            f"/v1/send/archive?FromDate={from_ts}&ToDate={to_ts}&pageSize=100&pageNumber=1",
            key,
        )
        if archive_rows is not None:
            synced_rows.extend(archive_rows)
            archive_synced_at = timezone.now()

    if synced_rows:
        _upsert_provider_rows(synced_rows)

    SmsCreditReading.objects.create(
        started_at=started,
        read_at=timezone.now(),
        credit=credit,
        outcome=SmsCreditReading.Outcome.READ,
        archive_synced_at=archive_synced_at,
    )
    return True
