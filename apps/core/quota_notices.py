"""What is wrong with sending mail or SMS, in sentences.

What stops messages, or soon will, shows on every panel page as one line. How fresh a provider's
counts are stops nothing, so it shows only on the first page and in that provider's own log. The
messaging status page shows all of it again with the figures behind it, from this one list.
"""

from __future__ import annotations

from collections.abc import Container, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.db import transaction
from django.utils.translation import gettext as _

from apps.core import email_log, sms_log
from apps.core.formatting import panel_decimal, panel_jalali, to_panel_digits


@dataclass(frozen=True)
class QuotaLine:
    text: str
    # "error" or "warning"; what the reader sees as «خطا» or «هشدار».
    tone: str
    # Messages are not going out at all, or only the security ones are.
    stops_sending: bool = False
    # Only the reading of a provider's own counts or reports; sending goes on as usual.
    about_reading: bool = False

    @property
    def status_tone(self) -> str:
        return "problem" if self.tone == "error" else "attention"


@dataclass(frozen=True)
class QuotaNotice:
    kind: str
    tone: str
    lines: tuple[QuotaLine, ...]
    # The counts behind a warning or a plain reading; an error is about something else.
    figures: str = ""


def _isolated(value: datetime | None) -> str:
    """A date as one run inside the sentence, without markup."""
    return f"\u2068{panel_jalali(value)}\u2069"


def mail_quota() -> dict[str, Any]:
    """The shop's mail counts with what they mean for sending."""
    try:
        totals = email_log.usage()
        if totals.get("unavailable"):
            return {**totals, "error": True}
        daily, monthly = totals["daily"], totals["monthly_brake"]
        daily_limit, monthly_limit = email_log.DAILY_LIMIT, email_log.MONTHLY_LIMIT
        exhausted = daily >= daily_limit or totals["monthly"] >= monthly_limit
        provider_full = not exhausted and monthly >= monthly_limit
        return {
            **totals,
            "daily_limit": daily_limit,
            "monthly_limit": monthly_limit,
            "daily_remaining": max(0, daily_limit - daily),
            "monthly_remaining": max(0, monthly_limit - monthly),
            "warning": daily >= daily_limit * 0.8 or monthly >= monthly_limit * 0.8,
            "reserve": daily >= daily_limit - email_log.DAILY_RESERVE
            or monthly >= monthly_limit - email_log.MONTHLY_RESERVE,
            "exhausted": exhausted,
            "provider_full": provider_full,
            "error": exhausted or provider_full or bool(totals.get("provider_error")),
        }
    except Exception:  # noqa: BLE001 — the reader must be told of an accounting outage
        return {"error": True, "unavailable": True}


def sms_quota() -> dict[str, Any]:
    try:
        with transaction.atomic():  # a failed count must not end the caller's transaction
            return sms_log.usage()
    except Exception:  # noqa: BLE001 — the reader must be told of an accounting outage
        return {"error": True, "unavailable": True}


def mail_lines(quota: Mapping[str, Any]) -> list[QuotaLine]:
    if quota.get("unavailable"):
        return [
            QuotaLine(
                _(
                    "تعداد ایمیل‌های فرستاده‌شده در دسترس نیست، پس فعلاً فقط ایمیل‌های امنیتی را می‌فرستیم. تنظیمات و اتصال پایگاه داده را ببینید."
                ),
                "error",
                stops_sending=True,
            )
        ]
    lines: list[QuotaLine] = []
    if quota.get("exhausted"):
        lines.append(
            QuotaLine(
                _("سهمیه‌ی ایمیل تمام شده است و فعلاً هیچ ایمیلی نمی‌فرستیم."),
                "error",
                stops_sending=True,
            )
        )
    elif quota.get("provider_full"):
        lines.append(
            QuotaLine(
                _(
                    "سهمیه‌ی ماهانه‌ی SMTP2GO تمام شده است. فعلاً فقط ایمیل‌های "
                    "امنیتی را می‌فرستیم، آن هم اگر SMTP2GO قبول کند."
                ),
                "error",
                stops_sending=True,
            )
        )
    provider_errors = {
        "gap": _("تعداد ایمیل‌ها در فروشگاه و SMTP2GO بیش از ۵ تا فرق دارد."),
        "failed": _("آخرین تلاش برای گرفتن تعداد ایمیل‌ها از SMTP2GO ناموفق بود."),
        "stale": _("تعداد ایمیل‌هایی که از SMTP2GO گرفته‌ایم به‌روز نیست."),
        "cycle": _(
            "ماه SMTP2GO از %(provider)s شروع شده، ولی فروشگاه آن را از %(shop)s حساب می‌کند."
        )
        % {
            "provider": _isolated(quota.get("provider_cycle_start")),
            "shop": _isolated(quota.get("monthly_start")),
        },
    }
    provider_error = quota.get("provider_error")
    if provider_error:
        lines.append(QuotaLine(provider_errors[provider_error], "warning", about_reading=True))
    if not quota.get("exhausted") and not quota.get("provider_full"):
        if quota.get("reserve"):
            lines.append(
                QuotaLine(
                    _(
                        "باقی‌مانده‌ی سهمیه را برای ایمیل‌های امنیتی نگه داشته‌ایم. ایمیل‌های سفارش در صف می‌مانند تا سهمیه آزاد شود."
                    ),
                    "warning",
                )
            )
        else:
            if quota.get("warning"):
                lines.append(QuotaLine(_("بیشتر سهمیه‌ی ایمیل مصرف شده است."), "warning"))
            if quota.get("unpaid_full"):
                lines.append(
                    QuotaLine(
                        _(
                            "سفارش‌های پرداخت‌نشده نصف سهمیه‌ی ایمیل را مصرف کرده‌اند. ایمیل ثبت و لغو آن‌ها در صف می‌ماند تا سهمیه آزاد شود و بقیه‌ی ایمیل‌ها فرستاده می‌شود."
                        ),
                        "warning",
                    )
                )
    return lines


def sms_lines(quota: Mapping[str, Any]) -> list[QuotaLine]:
    if quota.get("unavailable"):
        return [
            QuotaLine(
                _("وضعیت ارسال پیامک در دسترس نیست. تنظیمات و اتصال پایگاه داده را ببینید."),
                "error",
            )
        ]
    lines: list[QuotaLine] = []
    if quota.get("daily_exhausted"):
        lines.append(
            QuotaLine(
                _("سهمیه‌ی روزانه‌ی پیامک فروشگاه تمام شده است و فعلاً پیامکی نمی‌فرستیم."),
                "error",
                stops_sending=True,
            )
        )
    provider_errors = {
        "empty": _("اعتبار SMS.ir تمام شده است و پیامکی فرستاده نمی‌شود. آن را شارژ کنید."),
        "failed": _("آخرین تلاش برای گرفتن وضعیت SMS.ir ناموفق بود."),
        "stale": _("وضعیت SMS.ir به‌روز نیست."),
    }
    provider_error = quota.get("provider_error")
    if provider_error:
        empty = provider_error == "empty"
        lines.append(
            QuotaLine(
                provider_errors[provider_error],
                "error" if empty else "warning",
                stops_sending=empty,
                about_reading=not empty,
            )
        )
    if quota.get("low_credit"):
        lines.append(
            QuotaLine(_("اعتبار SMS.ir کم شده است. پیش از تمام شدن، آن را شارژ کنید."), "warning")
        )
    if quota.get("daily_warning"):
        lines.append(QuotaLine(_("در این ۲۴ ساعت پیامک‌های زیادی فرستاده شده است."), "warning"))
    elif quota.get("daily_unavailable"):
        lines.append(
            QuotaLine(
                _("شمارش پیامک‌های ۲۴ ساعت گذشته فعلاً در دسترس نیست."),
                "warning",
                about_reading=True,
            )
        )
    report_errors = {
        "failed": _("اعتبار SMS.ir را گرفتیم، ولی گزارش تحویلش را نتوانستیم بگیریم."),
        "stale": _("گزارش تحویل SMS.ir به‌روز نیست."),
        "archive_failed": _("آخرین تلاش برای گرفتن آرشیو گزارش‌های SMS.ir ناموفق بود."),
        "archive_partial": _(
            "آرشیو ۳۰ روزه‌ی SMS.ir بیش از ۵۰۰۰ پیامک دارد و فقط ۵۰۰۰ مورد جدیدتر خوانده شد."
        ),
        "archive_stale": _("آرشیو گزارش‌های SMS.ir به‌روز نیست."),
    }
    report_error = quota.get("report_error")
    if report_error:
        lines.append(QuotaLine(report_errors[report_error], "warning", about_reading=True))
    return lines


def _mail_figures(quota: Mapping[str, Any]) -> str:
    return _(
        "۲۴ ساعت گذشته: %(daily)s از %(daily_limit)s، ماه جاری: %(monthly)s از %(monthly_limit)s."
    ) % {
        name: to_panel_digits(quota[name])
        for name in ("daily", "daily_limit", "monthly", "monthly_limit")
    }


def _sms_figures(quota: Mapping[str, Any]) -> str:
    parts = []
    if not quota.get("daily_unavailable"):
        parts.append(
            _("دوره‌ی ۲۴ ساعته: %(used)s از %(limit)s.")
            % {
                "used": to_panel_digits(quota["daily_used"]),
                "limit": to_panel_digits(quota["daily_limit"]),
            }
        )
    if quota.get("provider_enabled") and quota.get("provider_read_at"):
        parts.append(
            _("اعتبار SMS.ir: %(credit)s پیامک.") % {"credit": panel_decimal(quota["credit"])}
        )
    return " ".join(parts)


def _notice(
    kind: str, quota: Mapping[str, Any], lines: list[QuotaLine], usual: str, *, readings: bool
) -> QuotaNotice | None:
    """One line for the page's top, or None when sending is fine and nobody asked."""
    shown = [line for line in lines if readings or not line.about_reading]
    if any(line.tone == "error" for line in shown):
        # What stopped sending reads first, whatever else is wrong.
        worst_first = sorted(shown, key=lambda line: (not line.stops_sending, line.tone != "error"))
        return QuotaNotice(kind, "error", tuple(worst_first))
    figures = _mail_figures if kind == "mail" else _sms_figures
    if shown:
        # Old counts are the trouble itself; they do not explain it.
        doubtful = bool(quota.get("provider_error"))
        return QuotaNotice(kind, "warning", tuple(shown), "" if doubtful else figures(quota))
    if quota.get("show_reading"):
        return QuotaNotice(kind, "info", (QuotaLine(usual, "info"),), figures(quota))
    return None


def notices(
    mail: Mapping[str, Any] | None, sms: Mapping[str, Any] | None, *, readings: Container[str]
) -> list[QuotaNotice]:
    """The lines for the top of a panel page; a quota this account may not see is None.
    `readings` names whose own count ("mail", "sms") the page says the freshness of."""
    found = [
        (
            _notice(
                "mail",
                mail,
                mail_lines(mail),
                _("ایمیل‌ها مثل همیشه فرستاده می‌شود."),
                readings="mail" in readings,
            )
            if mail
            else None
        ),
        (
            _notice(
                "sms",
                sms,
                sms_lines(sms),
                _("پیامک‌ها مثل همیشه فرستاده می‌شود."),
                readings="sms" in readings,
            )
            if sms
            else None
        ),
    ]
    return [notice for notice in found if notice is not None]
