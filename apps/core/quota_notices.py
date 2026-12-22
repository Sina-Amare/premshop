"""What is wrong with sending mail or SMS, in sentences.

Every panel page shows them as one line, and the messaging status page shows them again with
the figures behind them. Both read this one list, so the two never disagree.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.utils.translation import gettext as _

from apps.core.formatting import panel_decimal, panel_jalali, to_panel_digits


@dataclass(frozen=True)
class QuotaLine:
    text: str
    # "error" or "warning"; what the reader sees as «خطا» or «هشدار».
    tone: str
    # Messages are not going out at all, or only the security ones are.
    stops_sending: bool = False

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
                _("سهمیه‌ی ایمیل تمام شده است. تا آزاد شود، هیچ ایمیلی نمی‌فرستیم."),
                "error",
                stops_sending=True,
            )
        )
    elif quota.get("provider_full"):
        lines.append(
            QuotaLine(
                _(
                    "سهمیه‌ی ماهانه‌ی SMTP2GO پر شده است. فعلاً فقط ایمیل‌های امنیتی را می‌فرستیم، اگر SMTP2GO بپذیرد."
                ),
                "error",
                stops_sending=True,
            )
        )
    provider_errors = {
        "gap": _("شمارش فروشگاه و SMTP2GO بیش از ۵ ایمیل با هم فرق دارد."),
        "failed": _("آخرین بار نتوانستیم شمارش SMTP2GO را بخوانیم."),
        "stale": _("شمارش SMTP2GO به‌روز نیست."),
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
        lines.append(QuotaLine(provider_errors[provider_error], "error"))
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
        elif quota.get("warning"):
            lines.append(QuotaLine(_("مصرف ایمیل به سقف سهمیه نزدیک شده است."), "warning"))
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
                _("سقف روزانه‌ی پیامک فروشگاه پر شده است. تا آزاد شدن آن پیامکی فرستاده نمی‌شود."),
                "error",
                stops_sending=True,
            )
        )
    provider_errors = {
        "empty": _("اعتبار SMS.ir تمام شده است. تا شارژ نشود، پیامکی فرستاده نمی‌شود."),
        "failed": _("آخرین بار نتوانستیم وضعیت SMS.ir را بخوانیم."),
        "stale": _("وضعیت SMS.ir به‌روز نیست."),
    }
    provider_error = quota.get("provider_error")
    if provider_error:
        lines.append(
            QuotaLine(
                provider_errors[provider_error], "error", stops_sending=provider_error == "empty"
            )
        )
    if quota.get("low_credit"):
        lines.append(
            QuotaLine(_("اعتبار SMS.ir کم شده است. پیش از تمام شدن، آن را شارژ کنید."), "warning")
        )
    if quota.get("daily_warning"):
        lines.append(
            QuotaLine(_("تعداد پیامک‌های دوره‌ی ۲۴ ساعته‌ی فعلی بالا رفته است."), "warning")
        )
    elif quota.get("daily_unavailable"):
        lines.append(QuotaLine(_("شمارش سقف ۲۴ ساعته‌ی پیامک فعلاً در دسترس نیست."), "warning"))
    report_errors = {
        "failed": _("اعتبار خوانده شد، ولی آخرین بار نتوانستیم گزارش تحویل SMS.ir را بخوانیم."),
        "stale": _("گزارش تحویل SMS.ir به‌روز نیست."),
        "archive_failed": _("آخرین بار نتوانستیم آرشیو گزارش‌های SMS.ir را بخوانیم."),
        "archive_partial": _(
            "آرشیو ۳۰ روزه‌ی SMS.ir بیش از ۵۰۰۰ پیامک دارد و فقط ۵۰۰۰ مورد جدیدتر خوانده شد."
        ),
        "archive_stale": _("آرشیو گزارش‌های SMS.ir به‌روز نیست."),
    }
    report_error = quota.get("report_error")
    if report_error:
        lines.append(QuotaLine(report_errors[report_error], "warning"))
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
    kind: str, quota: Mapping[str, Any], lines: list[QuotaLine], usual: str
) -> QuotaNotice | None:
    """One line for the page's top, or None when sending is fine and nobody asked."""
    if quota.get("error"):
        # What stopped sending reads first, whatever else is wrong.
        worst_first = sorted(lines, key=lambda line: (not line.stops_sending, line.tone != "error"))
        return QuotaNotice(kind, "error", tuple(worst_first))
    figures = _mail_figures if kind == "mail" else _sms_figures
    if quota.get("warning"):
        return QuotaNotice(kind, "warning", tuple(lines), figures(quota))
    if quota.get("show_reading"):
        return QuotaNotice(kind, "info", (QuotaLine(usual, "info"),), figures(quota))
    return None


def notices(mail: Mapping[str, Any] | None, sms: Mapping[str, Any] | None) -> list[QuotaNotice]:
    """The lines for the top of a panel page; a quota this account may not see is None."""
    found = [
        (
            _notice("mail", mail, mail_lines(mail), _("ایمیل‌ها مثل همیشه فرستاده می‌شوند."))
            if mail
            else None
        ),
        (
            _notice("sms", sms, sms_lines(sms), _("پیامک‌ها مثل همیشه فرستاده می‌شوند."))
            if sms
            else None
        ),
    ]
    return [notice for notice in found if notice is not None]
