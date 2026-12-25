"""Mail accounting commits independently of the caller's authentication transaction."""

import calendar
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import connection
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext_lazy as _

logger = logging.getLogger(__name__)
PROTECTED = {"telegram_changed", "sms_budget", "delivery_code", "panel_signin", "many_openings"}
COUNTED = ["in_flight", "accepted", "uncertain"]
DAILY_LIMIT, MONTHLY_LIMIT = 200, 1000
DAILY_RESERVE, MONTHLY_RESERVE = 20, 100
# Mail about orders nobody has paid for has at most half of the ordinary allowance, so paid
# orders always have the rest. A paid order's cancellation is recorded under the same name and
# counts here too; that only makes the half smaller.
UNPAID = ["purchase_confirmation", "item_cancelled"]
DAILY_UNPAID = (DAILY_LIMIT - DAILY_RESERVE) // 2
MONTHLY_UNPAID = (MONTHLY_LIMIT - MONTHLY_RESERVE) // 2
PROVIDER_GAP = 5
PROVIDER_MAX_AGE = timedelta(minutes=15)


class MailQuotaExceeded(Exception):
    message = _("سهمیه‌ی ارسال ایمیل تمام شده است. بعداً دوباره ایمیل بفرستید.")


def fingerprint(address: str) -> str:
    return salted_hmac("mail-recipient", address.strip().lower(), algorithm="sha256").hexdigest()


@contextmanager
def _cursor() -> Iterator[Any]:
    independent = connection.copy()
    independent.settings_dict["OPTIONS"]["connect_timeout"] = 3
    try:
        independent.ensure_connection()
        independent.set_autocommit(True)
        with independent.cursor() as cursor:
            cursor.execute("SET statement_timeout = 2000")
            yield cursor
    finally:
        independent.close()


def _month(now: datetime) -> tuple[datetime, datetime, int]:
    anchor = date.fromisoformat(settings.EMAIL_QUOTA_RESET_DATE)
    starting_usage = int(settings.EMAIL_QUOTA_STARTING_USAGE)
    if anchor > now.date() or not 0 <= starting_usage <= 1000:
        raise ValueError("invalid mail allowance baseline")

    def boundary(month: int) -> datetime:
        year, zero_month = divmod(month, 12)
        number = zero_month + 1
        day = min(anchor.day, calendar.monthrange(year, number)[1])
        return datetime(year, number, day, tzinfo=UTC)

    month = now.year * 12 + now.month - 1
    if boundary(month) > now:
        month -= 1
    start, end = boundary(month), boundary(month + 1)
    baseline = starting_usage if start.date() == anchor else 0
    return start, end, baseline


def _usage(cursor: Any, now: datetime) -> dict[str, Any]:
    start, end, baseline = _month(now)
    daily_start = now - timedelta(hours=24)
    cursor.execute(
        "SELECT COUNT(*) FILTER (WHERE created_at > %s), "
        "COUNT(*) FILTER (WHERE created_at >= %s), "
        "MIN(created_at) FILTER (WHERE created_at > %s), "
        "COUNT(*) FILTER (WHERE created_at > %s AND template = ANY(%s)), "
        "COUNT(*) FILTER (WHERE created_at >= %s AND template = ANY(%s)) "
        "FROM core_mailattempt WHERE status = ANY(%s) AND created_at >= %s",
        [
            daily_start,
            start,
            daily_start,
            daily_start,
            UNPAID,
            start,
            UNPAID,
            COUNTED,
            min(start, daily_start),
        ],
    )
    daily, monthly, first_daily, unpaid_daily, unpaid_monthly = cursor.fetchone()
    return {
        "daily": daily,
        "monthly": monthly + baseline,
        "daily_reset": first_daily + timedelta(hours=24) if first_daily else now,
        "monthly_reset": end,
        "monthly_start": start,
        "unpaid_full": unpaid_daily >= DAILY_UNPAID or unpaid_monthly >= MONTHLY_UNPAID,
    }


def _same_cycle(provider_start: datetime | None, month_start: datetime | None) -> bool:
    # By day: until a new cycle's first send, SMTP2GO reports its start as the moment
    # of each reading, later on the same day the shop's month starts.
    return (
        provider_start is not None
        and month_start is not None
        and provider_start.date() == month_start.date()
    )


def local_count_at(at: datetime, cycle_start: datetime) -> int | None:
    start, _, baseline = _month(at)
    if not _same_cycle(cycle_start, start):
        return None
    with _cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM core_mailattempt "
            "WHERE status = ANY(%s) AND created_at >= %s AND created_at < %s",
            [COUNTED, start, at],
        )
        return int(cursor.fetchone()[0]) + baseline


def _provider_total(cursor: Any, month_start: datetime) -> int:
    if not settings.SMTP2GO_API_KEY:
        return 0
    cursor.execute(
        "SELECT used, started_at FROM core_mailcyclereading WHERE cycle_start >= %s "
        "AND cycle_start < %s AND used IS NOT NULL ORDER BY started_at DESC, id DESC LIMIT 1",
        [month_start, month_start + timedelta(days=1)],
    )
    row = cursor.fetchone()
    if row is None:
        return 0
    used, started = row
    # Reserve against the snapshot plus traffic that might not have reached it yet.
    cursor.execute(
        "SELECT COUNT(*) FROM core_mailattempt WHERE status = ANY(%s) AND created_at >= %s",
        [COUNTED, started],
    )
    return int(used + cursor.fetchone()[0])


def _provider_status(cursor: Any, now: datetime, month_start: datetime | None) -> dict[str, Any]:
    if not settings.SMTP2GO_API_KEY:
        return {}
    cursor.execute(
        "SELECT outcome FROM core_mailcyclereading ORDER BY started_at DESC, id DESC LIMIT 1"
    )
    latest = cursor.fetchone()
    cursor.execute(
        "SELECT used, allowance, local_used, read_at, cycle_start FROM core_mailcyclereading "
        "WHERE used IS NOT NULL ORDER BY started_at DESC, id DESC LIMIT 1"
    )
    successful = cursor.fetchone()
    used, allowance, local, read_at, start = successful or (None, None, None, None, None)
    if latest and latest[0] == "failed":
        error = "failed"
    elif read_at is None or now - read_at >= PROVIDER_MAX_AGE:
        error = "stale"
    elif not _same_cycle(start, month_start):
        error = "cycle"
    elif local is not None and abs(used - local) > PROVIDER_GAP:
        error = "gap"
    else:
        error = ""
    return {
        "provider_enabled": True,
        "provider_used": used,
        "provider_allowance": allowance,
        "provider_read_at": read_at,
        "provider_cycle_start": start,
        "provider_error": error,
    }


def reaches_customers() -> bool:
    """False while mail is only printed or kept, as on a developer's machine."""
    return bool(settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend")


def usage() -> dict[str, Any]:
    now = timezone.now()
    with _cursor() as cursor:
        try:
            totals = _usage(cursor, now)
        except ValueError, TypeError:
            return {"unavailable": True, **_provider_status(cursor, now, None)}
        provider = _provider_status(cursor, now, totals["monthly_start"])
        return {
            **totals,
            **provider,
            "monthly_brake": max(
                totals["monthly"], _provider_total(cursor, totals["monthly_start"])
            ),
        }


def unpaid_share_spent() -> bool:
    try:
        return bool(usage().get("unpaid_full"))
    except Exception as error:  # noqa: BLE001 — without counts, reserve() refuses all other mail
        accounting_error(error)
        return False


def reserve(name: str, recipients: list[str]) -> list[int]:
    now = timezone.now()
    ids = []
    with _cursor() as cursor:
        for address in recipients:
            cursor.execute(
                "INSERT INTO core_mailattempt "
                "(template, recipient_hash, created_at, status, error_type) "
                "VALUES (%s, %s, %s, 'in_flight', '') RETURNING id",
                [name, fingerprint(address), now],
            )
            ids.append(cursor.fetchone()[0])
        # shortcut: concurrent senders can overshoot, use atomic reservations if volume requires them.
        try:
            totals = _usage(cursor, now)
            if name not in PROTECTED:
                totals["monthly"] = max(
                    totals["monthly"], _provider_total(cursor, totals["monthly_start"])
                )
        except Exception as error:  # noqa: BLE001 — a bad baseline must not hide security sends
            accounting_error(error)
            if name in PROTECTED:
                return ids
            cursor.execute(
                "UPDATE core_mailattempt SET status = 'blocked', completed_at = %s "
                "WHERE id = ANY(%s)",
                [timezone.now(), ids],
            )
            raise MailQuotaExceeded from None
        daily, monthly = DAILY_LIMIT, MONTHLY_LIMIT
        if name not in PROTECTED:
            daily -= DAILY_RESERVE
            monthly -= MONTHLY_RESERVE
        if totals["daily"] > daily or totals["monthly"] > monthly:
            cursor.execute(
                "UPDATE core_mailattempt SET status = 'blocked', completed_at = %s "
                "WHERE id = ANY(%s)",
                [timezone.now(), ids],
            )
            raise MailQuotaExceeded
    return ids


def reply_code(error: Exception | None) -> int | None:
    """The server's own code. An answer that is not SMTP has none, or -1 from smtplib."""
    code = getattr(error, "smtp_code", None)
    return code if isinstance(code, int) and 100 <= code <= 599 else None


def finish(ids: list[int], status: str, error: Exception | None = None) -> None:
    if not ids:
        return
    with _cursor() as cursor:
        cursor.execute(
            "UPDATE core_mailattempt SET status = %s, completed_at = %s, "
            "error_type = %s, smtp_code = %s WHERE id = ANY(%s)",
            [
                status,
                timezone.now(),
                type(error).__name__[:64] if error else "",
                reply_code(error),
                ids,
            ],
        )


def accounting_error(error: Exception) -> None:
    logger.error("mail accounting unavailable: %s", type(error).__name__)
