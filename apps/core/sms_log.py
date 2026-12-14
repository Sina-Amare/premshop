"""SMS attempt accounting and SMS.ir credit status without storing phones or OTP texts."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.core import ratelimit
from apps.core.models import SmsAttempt, SmsCreditReading

logger = logging.getLogger(__name__)
LOW_CREDIT = Decimal("50")
PROVIDER_MAX_AGE = timedelta(minutes=15)
ARCHIVE_MAX_AGE = timedelta(hours=1)
WRITE_STATEMENT_TIMEOUT_MS = 1500
WRITE_LOCK_TIMEOUT_MS = 1000
BLOCKED_LOG_PER_PHONE = ratelimit.Limit("sms:blocked-log:phone", times=1, seconds=5 * 60)
BLOCKED_LOG_SHOP_HOURLY = ratelimit.Limit("sms:blocked-log:shop", times=60, seconds=60 * 60)
_ARABIC_PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_IRAN_MOBILE = re.compile(r"^09[0-9]{9}$")


def normalize_mobile(raw: object) -> str:
    """Return a canonical `09xxxxxxxxx` mobile string, or empty when invalid."""
    digits = re.sub(r"\D+", "", str(raw or "").translate(_ARABIC_PERSIAN_DIGITS))
    if digits.startswith("0098") and len(digits) == 14:
        digits = "0" + digits[4:]
    elif digits.startswith("98") and len(digits) == 12:
        digits = "0" + digits[2:]
    elif digits.startswith("9") and len(digits) == 10:
        digits = "0" + digits
    return digits if _IRAN_MOBILE.fullmatch(digits) else ""


def phone_fingerprint(mobile: object) -> str:
    normalized = normalize_mobile(mobile)
    if not normalized:
        return ""
    return salted_hmac("sms-recipient", normalized, algorithm="sha256").hexdigest()


def provider_enabled() -> bool:
    return settings.SMS_BACKEND == "smsir" and bool(settings.SMS_IR_API_KEY)


def send_modes() -> tuple[str, str]:
    login_mode = SmsAttempt.Mode.VERIFY if settings.SMS_IR_TEMPLATE_ID else SmsAttempt.Mode.BULK
    delivery_mode = (
        SmsAttempt.Mode.VERIFY if settings.SMS_IR_DELIVERY_TEMPLATE_ID else SmsAttempt.Mode.BULK
    )
    return login_mode, delivery_mode


def _apply_short_write_timeout() -> None:
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = %s", [WRITE_STATEMENT_TIMEOUT_MS])
            cursor.execute("SET LOCAL lock_timeout = %s", [WRITE_LOCK_TIMEOUT_MS])


def record_attempt(
    mobile: str,
    *,
    kind: str,
    mode: str,
    status: str,
    http_status: int | None = None,
    provider_status: int | None = None,
    message_id: int | None = None,
    cost: Decimal | None = None,
    started_at: datetime | None = None,
) -> None:
    """Persist one SMS attempt on a best-effort basis so logging never blocks a code send.

    If a provider report already created the row by `message_id`, merge the local
    send metadata (`kind`, `mode`, `status`, response codes) while keeping any
    carrier delivery status already recorded.
    """
    now = timezone.now()
    hashed = phone_fingerprint(mobile)
    try:
        try:
            with transaction.atomic():
                _apply_short_write_timeout()
                SmsAttempt.objects.create(
                    kind=kind,
                    mode=mode,
                    recipient_hash=hashed,
                    created_at=started_at or now,
                    completed_at=now,
                    status=status,
                    http_status=http_status,
                    provider_status=provider_status,
                    message_id=message_id,
                    cost=cost,
                )
        except IntegrityError:
            if message_id is None:
                raise
            with transaction.atomic():
                _apply_short_write_timeout()
                updates: dict[str, Any] = {
                    "kind": kind,
                    "mode": mode,
                    "status": status,
                    "http_status": http_status,
                    "provider_status": provider_status,
                    "completed_at": now,
                }
                if hashed:
                    updates["recipient_hash"] = hashed
                if cost is not None:
                    updates["cost"] = cost
                SmsAttempt.objects.filter(message_id=message_id).update(**updates)
    except Exception as error:  # noqa: BLE001 — logging must never break sign-in or delivery
        logger.warning("SMS attempt record failed: %s", type(error).__name__)


def record_blocked(mobile: str, *, kind: str) -> None:
    hashed = phone_fingerprint(mobile) or "unknown"
    if not ratelimit.hit(BLOCKED_LOG_PER_PHONE, f"{kind}:{hashed}"):
        return
    if not ratelimit.hit(BLOCKED_LOG_SHOP_HOURLY, "shop"):
        return
    login_mode, delivery_mode = send_modes()
    mode = login_mode if kind == SmsAttempt.Kind.LOGIN_CODE else delivery_mode
    record_attempt(mobile, kind=kind, mode=mode, status=SmsAttempt.Status.BLOCKED)


def usage() -> dict[str, Any]:
    now = timezone.now()
    daily_limit = ratelimit.SMS_DAILY_BUDGET.times
    daily_remaining = ratelimit.remaining(ratelimit.SMS_DAILY_BUDGET, "shop")
    daily_used = max(0, daily_limit - daily_remaining)
    daily_exhausted = daily_remaining == 0
    daily_warning = not daily_exhausted and daily_used >= ratelimit.SMS_ALERT_AT
    login_mode, delivery_mode = send_modes()
    enabled = provider_enabled()

    credit: Decimal | None = None
    read_at: datetime | None = None
    live_synced_at: datetime | None = None
    archive_synced_at: datetime | None = None
    provider_error = ""
    report_error = ""
    low_credit = False

    if enabled:
        latest = (
            SmsCreditReading.objects.order_by("-started_at", "-id")
            .values_list("outcome", flat=True)
            .first()
        )
        successful = (
            SmsCreditReading.objects.filter(outcome=SmsCreditReading.Outcome.READ)
            .order_by("-started_at", "-id")
            .values(
                "credit",
                "read_at",
                "live_outcome",
                "live_synced_at",
                "archive_outcome",
                "archive_synced_at",
            )
            .first()
        )
        last_archive_outcome = (
            SmsCreditReading.objects.filter(
                outcome=SmsCreditReading.Outcome.READ,
                archive_outcome__in=[
                    SmsCreditReading.Outcome.READ,
                    SmsCreditReading.Outcome.FAILED,
                ],
            )
            .order_by("-started_at", "-id")
            .values_list("archive_outcome", flat=True)
            .first()
        )
        if successful:
            credit = successful["credit"]
            read_at = successful["read_at"]
            live_synced_at = successful["live_synced_at"]
            archive_synced_at = successful["archive_synced_at"]
        if latest == SmsCreditReading.Outcome.FAILED:
            provider_error = "failed"
        elif read_at is None or now - read_at >= PROVIDER_MAX_AGE:
            provider_error = "stale"
        elif credit is not None and credit <= 0:
            provider_error = "empty"
        elif credit is not None and credit < LOW_CREDIT:
            low_credit = True

        if not provider_error and successful:
            if successful["live_outcome"] == SmsCreditReading.Outcome.FAILED:
                report_error = "failed"
            elif live_synced_at is None or now - live_synced_at >= PROVIDER_MAX_AGE:
                report_error = "stale"
            elif last_archive_outcome == SmsCreditReading.Outcome.FAILED:
                report_error = "archive_failed"
            elif archive_synced_at is None or now - archive_synced_at >= ARCHIVE_MAX_AGE:
                report_error = "archive_stale"

    warning = low_credit or daily_warning or bool(report_error)
    error = daily_exhausted or bool(provider_error)
    return {
        "provider_enabled": enabled,
        "credit": credit,
        "credit_low_threshold": LOW_CREDIT,
        "low_credit": low_credit,
        "provider_read_at": read_at,
        "live_synced_at": live_synced_at,
        "archive_synced_at": archive_synced_at,
        "provider_error": provider_error,
        "report_error": report_error,
        "daily_used": daily_used,
        "daily_limit": daily_limit,
        "daily_remaining": daily_remaining,
        "daily_alert_at": ratelimit.SMS_ALERT_AT,
        "daily_warning": daily_warning,
        "daily_exhausted": daily_exhausted,
        "login_mode": login_mode,
        "delivery_mode": delivery_mode,
        "warning": warning,
        "error": error,
    }
