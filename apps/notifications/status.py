"""Unified panel status and reporting for email (SMTP2GO), SMS (SMS.ir), and order messages."""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Greatest, Replace
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.accounts.models import User
from apps.catalog import supplier_feed
from apps.core import email_log, quota_notices, sms_log, workers
from apps.core import tasks as core_tasks
from apps.core.formatting import panel_moment
from apps.core.models import MailAttempt, MailCycleReading, SmsAttempt, SmsCreditReading
from apps.notifications.models import ConfirmationSweep, Notification

TEHRAN = ZoneInfo("Asia/Tehran")
PERIODS: dict[str, tuple[Any, int]] = {
    "today": (_("امروز"), 1),
    "7": (_("۷ روز اخیر"), 7),
    "30": (_("۳۰ روز اخیر"), 30),
}
DEFAULT_PERIOD = "30"
RECENT_ROWS = 15
REFRESH_COOLDOWN_SECONDS = 60
REFRESH_CACHE_PREFIX = "messaging-status:refresh"
REFRESH_PENDING_PREFIX = "messaging-status:refresh-pending"
REFRESH_PENDING_TTL = 180
# The minute run sends what is due, so five minutes past its time a message is late.
LATE_AFTER = timedelta(minutes=5)
_EMAIL_OFF = _("ایمیل در حالت آزمایشی است و چیزی به مشتری نمی‌رسد.")
_SMS_TEST = _("پیامک در حالت آزمایشی است و چیزی به گوشی مشتری نمی‌رسد.")
_SMS_NO_KEY = _("کلید SMS.ir روی سرور ثبت نشده است، برای همین پیامکی فرستاده نمی‌شود.")
logger = logging.getLogger(__name__)

_MAIL_STATUS_TONES: dict[str, str] = {
    MailAttempt.Status.IN_FLIGHT: "progress",
    MailAttempt.Status.ACCEPTED: "done",
    MailAttempt.Status.REJECTED: "problem",
    MailAttempt.Status.UNCERTAIN: "problem",
    MailAttempt.Status.BLOCKED: "problem",
}
_SMS_STATUS_TONES: dict[str, str] = {
    SmsAttempt.Status.IN_FLIGHT: "progress",
    SmsAttempt.Status.ACCEPTED: "done",
    SmsAttempt.Status.REJECTED: "problem",
    SmsAttempt.Status.UNCERTAIN: "problem",
    SmsAttempt.Status.BLOCKED: "problem",
}
_DELIVERY_TONES: dict[int, str] = {
    SmsAttempt.DeliveryState.DELIVERED: "done",
    SmsAttempt.DeliveryState.PROCESSING: "progress",
    SmsAttempt.DeliveryState.REACHED_TELECOM: "progress",
    SmsAttempt.DeliveryState.UNDELIVERED: "problem",
    SmsAttempt.DeliveryState.NOT_REACHED_TELECOM: "problem",
    SmsAttempt.DeliveryState.FAILED: "problem",
    SmsAttempt.DeliveryState.BLACKLISTED: "attention",
}


def period_start(key: str, now: datetime) -> datetime:
    days = PERIODS[key][1]
    today = datetime.combine(timezone.localtime(now, TEHRAN).date(), time.min, TEHRAN)
    return today - timedelta(days=days - 1)


def in_period(start: datetime) -> Q:
    """The messages that were made, tried or sent since then: a count of the status page and the
    list it opens are the same messages."""
    return Q(created_at__gte=start) | Q(last_attempt_at__gte=start) | Q(sent_at__gte=start)


def with_due_at(messages: QuerySet[Notification]) -> QuerySet[Notification]:
    """`due_at`: when a waiting message is to go, an email not before the quota frees up. A message
    that waits for nothing has none."""
    wait = ConfirmationSweep.objects.filter(pk=1).values("quota_wait_until")[:1]
    waiting = (Notification.Status.PENDING, Notification.Status.HELD)
    return messages.annotate(
        due_at=Case(
            When(
                status=Notification.Status.PENDING,
                channel=Notification.Channel.EMAIL,
                then=Greatest("next_attempt_at", Subquery(wait)),
            ),
            When(status__in=waiting, then=F("next_attempt_at")),
        )
    )


def background_section(user: User, now: datetime) -> dict[str, Any]:
    """The programs that must stay on beside the site: what each does, whether it is on, and
    how to start one that is off."""
    programs: list[dict[str, Any]] = [
        {
            "key": workers.ORDERS,
            "name": _("سفارش‌ها و پیام‌ها"),
            "work": _("پیام‌های سفارش، لغو سفارش‌های پرداخت‌نشده، کد ورود در تلگرام"),
            "command": "uv run python manage.py run_huey",
            "service": "worker",
        }
    ]
    # The supply pages are the owner's, and a shop without a connection reads no list.
    if user.is_superuser and supplier_feed.list_configured_keys():
        programs.append(
            {
                "key": workers.SUPPLIERS,
                "name": _("تأمین‌کننده‌ها"),
                "work": _("قیمت و موجودی پیشنهادها، بررسی خودکار پلن‌ها"),
                "command": "uv run python manage.py run_supplier_huey",
                "service": "supplier-worker",
            }
        )
    rows = [{**program, "state": workers.state(program["key"], at=now)} for program in programs]
    return {
        "programs": rows,
        "any_off": any(row["state"].is_off for row in rows),
        # Neither on nor off: their traces could not be read.
        "unknown": any(row["state"].is_unknown for row in rows),
    }


def _email_health(quota: dict[str, Any], off: bool) -> tuple[str, Any]:
    if quota.get("unavailable"):
        return "problem", _("در دسترس نیست")
    if off:
        return "closed", _("خاموش")
    if quota.get("exhausted") or quota.get("provider_full"):
        return "problem", _("سهمیه تمام شده")
    # Security mail leaves with the request that asks for it, order mail only with the program.
    if quota.get("reserve") or workers.is_off(workers.ORDERS):
        return "attention", _("فقط ایمیل‌های امنیتی")
    if quota.get("warning") or quota.get("unpaid_full"):
        return "attention", _("سهمیه کم مانده")
    return "done", _("عادی")


def _sms_health(quota: dict[str, Any], off: bool) -> tuple[str, Any]:
    if quota.get("unavailable"):
        return "problem", _("در دسترس نیست")
    if off:
        return "closed", _("خاموش")
    if quota.get("daily_exhausted"):
        return "problem", _("سهمیه تمام شده")
    if quota.get("provider_error") == "empty":
        return "problem", _("اعتبار تمام شده")
    if quota.get("low_credit"):
        return "attention", _("اعتبار کم مانده")
    if quota.get("daily_warning"):
        return "attention", _("سهمیه کم مانده")
    return "done", _("عادی")


def _pending_request(provider: str) -> tuple[datetime, int] | None:
    try:
        raw = cache.get(f"{REFRESH_PENDING_PREFIX}:{provider}")
    except Exception as error:  # noqa: BLE001 — show stored readings when cache is unavailable
        logger.warning("Pending refresh lookup failed for %s: %s", provider, type(error).__name__)
        return None
    if isinstance(raw, dict):
        raw_at = raw.get("at")
        raw_after_id = raw.get("after_id", 0)
        if not isinstance(raw_at, str) or not isinstance(raw_after_id, int):
            return None
        try:
            return datetime.fromisoformat(raw_at), raw_after_id
        except ValueError:
            return None
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw), 0
        except ValueError:
            return None
    return None


def _is_waiting(
    pending: tuple[datetime, int] | None,
    latest_started: datetime | None,
    latest_id: int | None,
) -> bool:
    if pending is None:
        return False
    pending_at, after_id = pending
    if latest_started is None or latest_started < pending_at:
        return True
    return latest_id is not None and latest_id <= after_id


def _reading(
    quota: dict[str, Any],
    lines: list[quota_notices.QuotaLine],
    *,
    waiting: bool,
    never: str,
    old: str,
    usual: str,
) -> dict[str, Any] | None:
    """The one line about a provider's own counts: when they were last read, or what is wrong with
    them. They stop no message, so the line says that too, unless sending has stopped by itself."""
    if not quota.get("provider_enabled"):
        return None
    read_at = quota.get("provider_read_at")
    doubts = [line.text for line in lines if line.about_reading]
    if quota.get("provider_error") == "stale":
        when = f"\u2068{panel_moment(read_at)}\u2069" if read_at else ""
        doubts[:1] = [old % {"when": when} if when else never]
    if doubts and usual and not any(line.stops_sending for line in lines):
        doubts.append(usual)
    return {"doubt": " ".join(doubts), "read_at": read_at, "waiting": waiting}


def _email_waits() -> bool:
    latest = (
        MailCycleReading.objects.order_by("-started_at", "-id").values("id", "started_at").first()
    )
    return _is_waiting(
        _pending_request("email"),
        latest["started_at"] if latest else None,
        latest["id"] if latest else None,
    )


def _sms_reports(quota: dict[str, Any], waiting: bool) -> list[dict[str, Any]]:
    """How each of the three reports SMS.ir gives was last read, when they differ: one state for
    all of them is what the line about the reading has said."""
    if not quota.get("provider_enabled"):
        return []
    fresh, old, failed = _("به‌روز"), _("به‌روز نیست"), _("ناموفق")
    asked, first = _("در انتظار به‌روزرسانی"), _("در انتظار اولین گزارش")
    never_read = quota.get("provider_read_at") is None
    provider_error = quota.get("provider_error", "")

    if waiting:
        credit = asked
    elif provider_error == "failed":
        credit = failed
    elif never_read:
        credit = first
    else:
        credit = old if provider_error == "stale" else fresh

    if waiting:
        live = asked
    elif quota.get("live_outcome") == SmsCreditReading.Outcome.FAILED:
        live = failed
    elif quota.get("live_synced_at") is None:
        live = first if never_read else old
    else:
        live = old if quota.get("live_stale") else fresh

    outcome = quota.get("archive_outcome", "")
    if quota.get("archive_in_progress"):
        archive = _("در حال دریافت")
    elif (
        waiting and not quota.get("archive_in_cooldown") and not quota.get("archive_window_capped")
    ):
        archive = asked
    elif outcome == SmsCreditReading.ArchiveOutcome.FAILED:
        archive = _("ناموفق (در انتظار نوبت بعدی)") if quota.get("archive_in_cooldown") else failed
    elif outcome == SmsCreditReading.ArchiveOutcome.PAUSED:
        archive = _("در حال دریافت")
    elif outcome == SmsCreditReading.ArchiveOutcome.PARTIAL:
        archive = _("ناقص (بیش از ۵۰۰۰ پیامک)")
    elif quota.get("archive_synced_at") is None:
        archive = first if never_read else old
    else:
        archive = old if quota.get("archive_stale") else fresh

    if credit == live == archive:
        return []
    return [
        {"key": "credit", "label": _("اعتبار"), "state": credit},
        {"key": "live", "label": _("گزارش تحویل امروز"), "state": live},
        {"key": "archive", "label": _("آرشیو ۳۰ روزه"), "state": archive},
    ]


def _near(used: Any, limit: Any) -> bool:
    """Whether this one count is what the quota warning is about, by the warning's own 80%."""
    return isinstance(used, int) and isinstance(limit, int) and used >= limit * 0.8


def email_section(start: datetime, quota: dict[str, Any]) -> dict[str, Any]:
    counts = MailAttempt.objects.filter(created_at__gte=start).aggregate(
        total=Count("id"),
        accepted=Count("id", filter=Q(status=MailAttempt.Status.ACCEPTED)),
        rejected=Count("id", filter=Q(status=MailAttempt.Status.REJECTED)),
        uncertain=Count("id", filter=Q(status=MailAttempt.Status.UNCERTAIN)),
        blocked=Count("id", filter=Q(status=MailAttempt.Status.BLOCKED)),
    )
    counts["problem"] = counts["rejected"] + counts["uncertain"] + counts["blocked"]
    recent = [
        {
            "obj": row,
            "tone": _MAIL_STATUS_TONES.get(row.status, "closed"),
            "status_label": row.get_status_display(),
            "template_label": row.get_template_display(),
        }
        for row in MailAttempt.objects.filter(created_at__gte=start).order_by("-created_at", "-pk")[
            :RECENT_ROWS
        ]
    ]
    provider_used = quota.get("provider_used")
    provider_allowance = quota.get("provider_allowance")
    provider_remaining = (
        max(0, provider_allowance - provider_used)
        if isinstance(provider_used, int) and isinstance(provider_allowance, int)
        else None
    )
    shop_monthly = quota.get("monthly")
    monthly_limit = quota.get("monthly_limit")
    shop_monthly_remaining = (
        max(0, monthly_limit - shop_monthly)
        if isinstance(shop_monthly, int) and isinstance(monthly_limit, int)
        else None
    )
    off = "" if email_log.reaches_customers() else _EMAIL_OFF
    health_tone, health_label = _email_health(quota, bool(off))
    lines = quota_notices.mail_lines(quota)
    return {
        "quota": quota,
        "off": off,
        "health_tone": health_tone,
        "health_label": health_label,
        "lines": [line for line in lines if not line.about_reading],
        "reading": _reading(
            quota,
            lines,
            waiting=_email_waits(),
            never=gettext("هنوز تعداد ایمیل‌ها را از SMTP2GO نگرفته‌ایم."),
            old=gettext("تعداد ایمیل‌هایی که از SMTP2GO گرفته‌ایم مربوط به %(when)s است."),
            usual=(
                ""
                if off or workers.is_off(workers.ORDERS)
                else gettext("ایمیل‌ها مثل همیشه فرستاده می‌شود.")
            ),
        ),
        "provider_remaining": provider_remaining,
        "shop_monthly_remaining": shop_monthly_remaining,
        "daily_near": _near(quota.get("daily"), quota.get("daily_limit")),
        "monthly_near": _near(shop_monthly, monthly_limit),
        "period_counts": counts,
        "recent": recent,
    }


def sms_section(start: datetime, quota: dict[str, Any]) -> dict[str, Any]:
    counts = SmsAttempt.objects.filter(created_at__gte=start).aggregate(
        total=Count("id"),
        accepted=Count("id", filter=Q(status=SmsAttempt.Status.ACCEPTED)),
        rejected=Count("id", filter=Q(status=SmsAttempt.Status.REJECTED)),
        uncertain=Count("id", filter=Q(status=SmsAttempt.Status.UNCERTAIN)),
        blocked=Count("id", filter=Q(status=SmsAttempt.Status.BLOCKED)),
        delivered=Count("id", filter=Q(delivery_state=SmsAttempt.DeliveryState.DELIVERED)),
        in_transit=Count(
            "id",
            filter=Q(
                delivery_state__in=[
                    SmsAttempt.DeliveryState.PROCESSING,
                    SmsAttempt.DeliveryState.REACHED_TELECOM,
                ]
            ),
        ),
        undelivered=Count(
            "id",
            filter=Q(
                delivery_state__in=[
                    SmsAttempt.DeliveryState.UNDELIVERED,
                    SmsAttempt.DeliveryState.NOT_REACHED_TELECOM,
                    SmsAttempt.DeliveryState.FAILED,
                ]
            ),
        ),
        blacklisted=Count("id", filter=Q(delivery_state=SmsAttempt.DeliveryState.BLACKLISTED)),
        cost_total=Sum("cost"),
    )
    counts["cost_total"] = counts["cost_total"] or Decimal("0.00")
    counts["failed_total"] = counts["rejected"] + counts["undelivered"]
    counts["problem"] = (
        counts["failed_total"] + counts["uncertain"] + counts["blacklisted"] + counts["blocked"]
    )
    recent = [
        {
            "obj": row,
            "status_tone": _SMS_STATUS_TONES.get(row.status, "closed"),
            "status_label": row.get_status_display(),
            "delivery_tone": (
                _DELIVERY_TONES.get(row.delivery_state, "closed")
                if row.delivery_state is not None
                else ""
            ),
            "delivery_label": (
                row.get_delivery_state_display() if row.delivery_state is not None else ""
            ),
            "kind_label": row.get_kind_display(),
            "mode_label": row.get_mode_display(),
        }
        for row in SmsAttempt.objects.filter(created_at__gte=start).order_by("-created_at", "-pk")[
            :RECENT_ROWS
        ]
    ]
    mode_labels = dict(SmsAttempt.Mode.choices)
    off: Any = ""
    if not sms_log.provider_enabled():
        off = _SMS_TEST if settings.SMS_BACKEND == "fake" else _SMS_NO_KEY
    health_tone, health_label = _sms_health(quota, bool(off))
    lines = quota_notices.sms_lines(quota)
    waiting = _is_waiting(
        _pending_request("sms"),
        quota.get("last_reading_started_at"),
        quota.get("last_reading_id"),
    )
    return {
        "quota": quota,
        "off": off,
        "health_tone": health_tone,
        "health_label": health_label,
        "lines": [line for line in lines if not line.about_reading],
        "reading": _reading(
            quota,
            lines,
            waiting=waiting,
            never=gettext("هنوز وضعیت SMS.ir را نگرفته‌ایم."),
            old=gettext("آخرین وضعیت SMS.ir مربوط به %(when)s است."),
            usual=gettext("پیامک‌ها مثل همیشه فرستاده می‌شود."),
        ),
        "reports": _sms_reports(quota, waiting),
        "login_mode_label": mode_labels.get(quota.get("login_mode", ""), _("نامشخص")),
        "delivery_mode_label": mode_labels.get(quota.get("delivery_mode", ""), _("نامشخص")),
        "period_counts": counts,
        "recent": recent,
    }


def given_up(start: datetime) -> QuerySet[Notification]:
    """Customers' messages that failed for good since then, with no other way left to arrive: the
    same news in the other channel was not sent and does not wait either."""
    key = OuterRef("dedupe_key")
    in_other_channel = Notification.objects.filter(
        dedupe_key__in=[
            Replace(key, Value(":telegram"), Value(":email")),
            Replace(key, Value(":email"), Value(":telegram")),
        ],
        status__in=[
            Notification.Status.SENT,
            Notification.Status.PENDING,
            Notification.Status.HELD,
        ],
    )
    return (
        Notification.objects.filter(in_period(start), status=Notification.Status.FAILED)
        .exclude(last_error_class="superseded")
        .exclude(template_name=Notification.Template.CLAIM)
        .filter(~Exists(in_other_channel))
    )


def notifications_section(period: str, start: datetime, now: datetime) -> dict[str, Any]:
    """How many order messages went out, wait or failed, each with the list it counts."""
    recent = in_period(start)
    sent = recent & Q(status=Notification.Status.SENT)
    counts = with_due_at(Notification.objects.all()).aggregate(
        telegram_sent=Count("id", filter=sent & Q(channel=Notification.Channel.TELEGRAM)),
        email_sent=Count("id", filter=sent & Q(channel=Notification.Channel.EMAIL)),
        failed=Count("id", filter=recent & Q(status=Notification.Status.FAILED)),
        # What waits now, however long ago it was made.
        pending=Count("id", filter=Q(status=Notification.Status.PENDING)),
        held=Count("id", filter=Q(status=Notification.Status.HELD)),
        late=Count(
            "id",
            filter=Q(status=Notification.Status.PENDING, due_at__lt=now - LATE_AFTER),
        ),
    )
    rows: list[dict[str, Any]] = [
        {
            "label": _("ارسال‌شده در تلگرام"),
            "count": counts["telegram_sent"],
            "query": f"status__exact=sent&channel__exact=telegram&period={period}",
        },
        {
            "label": _("ارسال‌شده با ایمیل"),
            "count": counts["email_sent"],
            "query": f"status__exact=sent&channel__exact=email&period={period}",
        },
        {
            "label": _("در انتظار ارسال"),
            "count": counts["pending"],
            "query": "status__exact=pending",
            "late": counts["late"],
        },
        {
            "label": _("ناموفق"),
            "count": counts["failed"],
            "query": f"status__exact=failed&period={period}",
            "tone": "problem" if counts["failed"] else "",
        },
    ]
    if counts["held"]:
        held = {
            "label": Notification.Status.HELD.label,
            "count": counts["held"],
            "query": "status__exact=held",
        }
        rows.insert(3, held)
    return {"counts": counts, "rows": rows}


def refresh_providers(user: User) -> dict[str, list[str]]:
    """Queue permitted upstream refreshes through Huey with independent per-provider cooldowns."""
    eligible: list[tuple[str, Any, Any]] = []
    if user.has_perm("core.view_mailattempt") and settings.SMTP2GO_API_KEY:
        eligible.append(("email", core_tasks.read_mail_cycle, MailCycleReading))
    if user.has_perm("core.view_smsattempt") and sms_log.provider_enabled():
        eligible.append(("sms", core_tasks.read_sms_status, SmsCreditReading))

    queued: list[str] = []
    failed: list[str] = []
    throttled: list[str] = []
    for name, task, reading_model in eligible:
        cooldown_key = f"{REFRESH_CACHE_PREFIX}:{name}"
        try:
            acquired = cache.add(cooldown_key, 1, timeout=REFRESH_COOLDOWN_SECONDS)
        except Exception as error:  # noqa: BLE001 — never bypass cooldown on cache loss
            logger.warning("Refresh cooldown check failed for %s: %s", name, type(error).__name__)
            failed.append(name)
            continue
        if not acquired:
            throttled.append(name)
            continue
        requested_at = timezone.now()
        after_id = int(
            reading_model.objects.order_by("-id").values_list("id", flat=True).first() or 0
        )
        try:
            task()
        except (
            Exception
        ) as error:  # noqa: BLE001 — isolate one provider's queue error from the other
            try:
                cache.delete(cooldown_key)
            except Exception as del_error:  # noqa: BLE001
                logger.warning(
                    "Refresh cooldown cleanup failed for %s: %s",
                    name,
                    type(del_error).__name__,
                )
            logger.warning("Queueing manual refresh for %s failed: %s", name, type(error).__name__)
            failed.append(name)
            continue
        try:
            cache.set(
                f"{REFRESH_PENDING_PREFIX}:{name}",
                {"at": requested_at.isoformat(), "after_id": after_id},
                timeout=REFRESH_PENDING_TTL,
            )
        except (
            Exception
        ) as error:  # noqa: BLE001 — task is already queued even if marker write fails
            logger.warning(
                "Refresh pending marker write failed for %s: %s", name, type(error).__name__
            )
        queued.append(name)

    return {
        "eligible": [name for name, _, _ in eligible],
        "queued": queued,
        "failed": failed,
        "throttled": throttled,
    }
