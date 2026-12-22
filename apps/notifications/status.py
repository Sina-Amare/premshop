"""Unified panel status and reporting for email (SMTP2GO), SMS (SMS.ir), and order messages."""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Q, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.accounts.models import User
from apps.core import quota_notices, sms_log
from apps.core import tasks as core_tasks
from apps.core.models import MailAttempt, MailCycleReading, SmsAttempt, SmsCreditReading
from apps.notifications.models import Notification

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


def _email_health(quota: dict[str, Any]) -> tuple[str, Any]:
    if quota.get("unavailable"):
        return "problem", _("در دسترس نیست")
    if quota.get("exhausted") or quota.get("provider_full"):
        return "problem", _("سهمیه پر است")
    if quota.get("provider_error"):
        return "problem", _("نیاز به رسیدگی")
    if quota.get("reserve"):
        return "attention", _("فقط ایمیل‌های امنیتی")
    if quota.get("warning"):
        return "attention", _("نزدیک به سقف")
    return "done", _("عادی")


def _sms_health(quota: dict[str, Any]) -> tuple[str, Any]:
    if quota.get("unavailable"):
        return "problem", _("در دسترس نیست")
    if quota.get("daily_exhausted"):
        return "problem", _("سقف روزانه پر است")
    if quota.get("provider_error") == "empty":
        return "problem", _("اعتبار تمام شده")
    if quota.get("provider_error"):
        return "problem", _("نیاز به رسیدگی")
    if quota.get("low_credit"):
        return "attention", _("اعتبار کم")
    if quota.get("daily_warning"):
        return "attention", _("مصرف روزانه بالا")
    if quota.get("report_error"):
        return "attention", _("گزارش تحویل به‌روز نیست")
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


def _email_readings(quota: dict[str, Any]) -> list[dict[str, Any]]:
    if not quota.get("provider_enabled"):
        return []
    latest = (
        MailCycleReading.objects.order_by("-started_at", "-id").values("id", "started_at").first()
    )
    waiting = _is_waiting(
        _pending_request("email"),
        latest["started_at"] if latest else None,
        latest["id"] if latest else None,
    )
    error = quota.get("provider_error", "")
    if waiting:
        tone, state = "progress", _("در انتظار به‌روزرسانی")
    elif error == "failed":
        tone, state = "problem", _("ناموفق")
    elif error == "stale":
        tone, state = "problem", _("به‌روز نیست")
    elif error in ("gap", "cycle"):
        tone, state = "problem", _("نیاز به رسیدگی")
    elif quota.get("provider_read_at") is None:
        tone, state = "progress", _("در انتظار نخستین گزارش")
    else:
        tone, state = "done", _("به‌روز")
    return [
        {"key": "smtp2go", "label": _("سهمیه‌ی ماهانه‌ی SMTP2GO"), "tone": tone, "state": state}
    ]


def _sms_readings(quota: dict[str, Any]) -> list[dict[str, Any]]:
    if not quota.get("provider_enabled"):
        return []
    waiting = _is_waiting(
        _pending_request("sms"),
        quota.get("last_reading_started_at"),
        quota.get("last_reading_id"),
    )
    provider_error = quota.get("provider_error", "")

    if waiting:
        credit_tone, credit_state = "progress", _("در انتظار به‌روزرسانی")
    elif provider_error == "failed":
        credit_tone, credit_state = "problem", _("ناموفق")
    elif provider_error == "stale":
        credit_tone, credit_state = "problem", _("به‌روز نیست")
    elif provider_error == "empty":
        credit_tone, credit_state = "problem", _("اعتبار تمام شده")
    elif quota.get("provider_read_at") is None:
        credit_tone, credit_state = "progress", _("در انتظار نخستین گزارش")
    else:
        credit_tone, credit_state = "done", _("به‌روز")

    if waiting:
        live_tone, live_state = "progress", _("در انتظار به‌روزرسانی")
    elif quota.get("live_outcome") == SmsCreditReading.Outcome.FAILED:
        live_tone, live_state = "problem", _("ناموفق")
    elif quota.get("live_synced_at") is None:
        if quota.get("provider_read_at") is None:
            live_tone, live_state = "progress", _("در انتظار نخستین گزارش")
        else:
            live_tone, live_state = "attention", _("به‌روز نیست")
    elif quota.get("live_stale"):
        live_tone, live_state = "attention", _("به‌روز نیست")
    else:
        live_tone, live_state = "done", _("به‌روز")

    archive_outcome = quota.get("archive_outcome", "")
    if quota.get("archive_in_progress"):
        archive_tone, archive_state = "progress", _("در حال دریافت")
    elif (
        waiting and not quota.get("archive_in_cooldown") and not quota.get("archive_window_capped")
    ):
        archive_tone, archive_state = "progress", _("در انتظار به‌روزرسانی")
    elif archive_outcome == SmsCreditReading.ArchiveOutcome.FAILED:
        if quota.get("archive_in_cooldown"):
            archive_tone, archive_state = "problem", _("ناموفق (در انتظار نوبت بعدی)")
        else:
            archive_tone, archive_state = "problem", _("ناموفق")
    elif archive_outcome == SmsCreditReading.ArchiveOutcome.PAUSED:
        archive_tone, archive_state = "attention", _("در انتظار ادامه‌ی صفحه‌ها")
    elif archive_outcome == SmsCreditReading.ArchiveOutcome.PARTIAL:
        archive_tone, archive_state = "attention", _("ناقص (بیش از ۵۰۰۰ پیامک)")
    elif quota.get("archive_synced_at") is None:
        if quota.get("provider_read_at") is None:
            archive_tone, archive_state = "progress", _("در انتظار نخستین گزارش")
        else:
            archive_tone, archive_state = "attention", _("به‌روز نیست")
    elif quota.get("archive_stale"):
        archive_tone, archive_state = "attention", _("به‌روز نیست")
    else:
        archive_tone, archive_state = "done", _("به‌روز")

    return [
        {"key": "credit", "label": _("اعتبار SMS.ir"), "tone": credit_tone, "state": credit_state},
        {"key": "live", "label": _("گزارش تحویل امروز"), "tone": live_tone, "state": live_state},
        {
            "key": "archive",
            "label": _("آرشیو ۳۰ روزه"),
            "tone": archive_tone,
            "state": archive_state,
        },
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
    health_tone, health_label = _email_health(quota)
    return {
        "quota": quota,
        "health_tone": health_tone,
        "health_label": health_label,
        "lines": quota_notices.mail_lines(quota),
        "readings": _email_readings(quota),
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
    health_tone, health_label = _sms_health(quota)
    return {
        "quota": quota,
        "health_tone": health_tone,
        "health_label": health_label,
        "lines": quota_notices.sms_lines(quota),
        "readings": _sms_readings(quota),
        "login_mode_label": mode_labels.get(quota.get("login_mode", ""), _("نامشخص")),
        "delivery_mode_label": mode_labels.get(quota.get("delivery_mode", ""), _("نامشخص")),
        "period_counts": counts,
        "recent": recent,
    }


def notifications_section(start: datetime) -> dict[str, Any]:
    counts = Notification.objects.aggregate(
        telegram_sent=Count(
            "id",
            filter=Q(
                channel=Notification.Channel.TELEGRAM,
                status=Notification.Status.SENT,
                sent_at__gte=start,
            ),
        ),
        email_sent=Count(
            "id",
            filter=Q(
                channel=Notification.Channel.EMAIL,
                status=Notification.Status.SENT,
                sent_at__gte=start,
            ),
        ),
        pending=Count(
            "id",
            filter=Q(status__in=[Notification.Status.PENDING, Notification.Status.HELD]),
        ),
        failed=Count(
            "id",
            filter=Q(status=Notification.Status.FAILED)
            & (
                Q(last_attempt_at__gte=start)
                | Q(last_attempt_at__isnull=True, created_at__gte=start)
            ),
        ),
        skipped=Count(
            "id",
            filter=Q(status=Notification.Status.SKIPPED, created_at__gte=start),
        ),
    )
    return {"counts": counts}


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
