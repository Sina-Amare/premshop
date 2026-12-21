from typing import Any, cast

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed, HttpResponseRedirect
from django.template.defaultfilters import linebreaksbr
from django.template.response import TemplateResponse
from django.urls import URLPattern, path
from django.utils import timezone
from django.utils.html import format_html, strip_tags
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin

from apps.accounts.models import User
from apps.core.admin import detail_fields
from apps.core.formatting import panel_moment, to_latin_digits, to_panel_digits
from apps.notifications import status as messaging_status
from apps.notifications.models import ConfirmationSweep, Notification


@admin.register(Notification)
class NotificationAdmin(ModelAdmin):
    search_fields = ("=order__order_number", "recipient")
    palette_private = True

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[Notification], search_term: str
    ) -> tuple[QuerySet[Notification], bool]:
        return super().get_search_results(request, queryset, to_latin_digits(search_term))

    list_display = (
        "order",
        "template_name",
        "channel",
        "status_pill",
        "recipient",
        "attempts_shown",
        "next_send",
        "last_error_class",
        "smtp_shown",
    )
    list_filter = ("status", "channel", "template_name")
    # The dedupe key is plumbing, and the message is read as text, not as the HTML source it
    # was built from; a channel's fields show only on that channel's messages.
    _SHOWN = tuple(
        field
        for field in detail_fields(Notification, {"id": _("شناسه")})
        if field not in ("dedupe_key", "text_body", "html_body")
    )
    _EMAIL_ONLY = ("subject", "recipient", "smtp_code_shown")
    _TELEGRAM_ONLY = ("chat_id",)

    def get_fields(self, request: HttpRequest, obj: Notification | None = None) -> Any:
        hidden = (
            self._EMAIL_ONLY
            if obj is not None and obj.channel == Notification.Channel.TELEGRAM
            else self._TELEGRAM_ONLY
        )
        return tuple(
            field for field in self._SHOWN if getattr(field, "__name__", field) not in hidden
        ) + ("message_text",)

    def get_readonly_fields(self, request: HttpRequest, obj: Notification | None = None) -> Any:
        return self.get_fields(request, obj)

    @admin.display(description=_("متن پیام"))
    def message_text(self, obj: Notification) -> str:
        # As the customer read it: the Telegram markup and email tags gone, the lines kept.
        # Escaped after stripping: what is left of a message is text, never markup.
        return linebreaksbr(strip_tags(obj.text_body), autoescape=True)

    actions = None
    list_select_related = ("order",)

    # The five status tones, as a plain column: the panel's CSS hides every `status_label`
    # column on a phone.
    @admin.display(description=_("وضعیت"), ordering="status")
    def status_pill(self, obj: Notification) -> str:
        tones: dict[str, str] = {
            Notification.Status.PENDING: "progress",
            Notification.Status.HELD: "progress",
            Notification.Status.SENT: "done",
            Notification.Status.FAILED: "problem",
        }
        tone = tones.get(obj.status, "closed")
        return format_html(
            '<span class="panel-pill" data-tone="{}">{}</span>', tone, obj.get_status_display()
        )

    # Counts and codes in Persian digits, as every other figure in the panel.
    @admin.display(
        description=Notification._meta.get_field("attempts").verbose_name, ordering="attempts"
    )
    def attempts_shown(self, obj: Notification) -> str:
        return to_panel_digits(obj.attempts)

    @admin.display(
        description=Notification._meta.get_field("smtp_code").verbose_name, ordering="smtp_code"
    )
    def smtp_shown(self, obj: Notification) -> str:
        return to_panel_digits(obj.smtp_code) if obj.smtp_code else "—"

    @admin.display(description=_("تلاش بعدی"))
    def next_send(self, obj: Notification) -> str:
        due = obj.next_attempt_at
        if obj.status == Notification.Status.PENDING and obj.channel == Notification.Channel.EMAIL:
            sweep = ConfirmationSweep.objects.filter(pk=1).first()
            if sweep and sweep.quota_wait_until and sweep.quota_wait_until > timezone.now():
                due = max(due, sweep.quota_wait_until) if due else sweep.quota_wait_until
        if not due:
            return "—"
        return format_html('<span class="panel-date">{}</span>', panel_moment(due))

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Notification | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Notification | None = None) -> bool:
        return False

    def get_urls(self) -> list[URLPattern]:
        return [
            path(
                "status/",
                self.admin_site.admin_view(self.messaging_status_view),
                name="notifications_messaging_status",
            ),
            *super().get_urls(),
        ]

    def messaging_status_view(self, request: HttpRequest) -> HttpResponse:
        user = cast(User, request.user)
        sees_email = user.has_perm("core.view_mailattempt")
        sees_sms = user.has_perm("core.view_smsattempt")
        sees_notifications = user.has_perm("notifications.view_notification")
        if not (sees_email or sees_sms or sees_notifications):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        raw_period = (
            request.POST.get("period", "")
            if request.method == "POST"
            else request.GET.get("period", "")
        )
        period = (
            raw_period
            if raw_period in messaging_status.PERIODS
            else messaging_status.DEFAULT_PERIOD
        )
        if request.method == "POST":
            outcome = messaging_status.refresh_providers(user)
            if not outcome["eligible"]:
                messages.info(request, _("سرویس بیرونی فعالی برای به‌روزرسانی تنظیم نشده است."))
            elif not outcome["queued"] and not outcome["failed"]:
                messages.info(
                    request,
                    _(
                        "همین الان درخواست به‌روزرسانی ثبت شده است. یک دقیقه دیگر دوباره امتحان کنید."
                    ),
                )
            elif outcome["queued"] and not outcome["failed"]:
                messages.info(
                    request,
                    _(
                        "درخواست به‌روزرسانی در صف پس‌زمینه ثبت شد. چند ثانیه بعد صفحه را دوباره بارگذاری کنید."
                    ),
                )
            elif outcome["queued"] and outcome["failed"]:
                messages.warning(
                    request,
                    _("فقط بخشی از درخواست‌های به‌روزرسانی در صف ثبت شد. وضعیت هر بخش را ببینید."),
                )
            else:
                messages.error(
                    request,
                    _("ثبت درخواست به‌روزرسانی در صف ناموفق بود. کمی بعد دوباره امتحان کنید."),
                )
            target = (
                request.path
                if not raw_period or raw_period not in messaging_status.PERIODS
                else f"{request.path}?period={period}"
            )
            return HttpResponseRedirect(target)
        base = self.admin_site.each_context(request)
        start = messaging_status.period_start(period, timezone.now())
        context: dict[str, Any] = {
            **base,
            "opts": self.opts,
            "title": _("وضعیت ارسال‌ها"),
            "periods": [(key, label) for key, (label, _days) in messaging_status.PERIODS.items()],
            "period": period,
            "start": start,
            "email_section": (
                messaging_status.email_section(start, base.get("mail_quota") or {})
                if sees_email
                else None
            ),
            "sms_section": (
                messaging_status.sms_section(start, base.get("sms_quota") or {})
                if sees_sms
                else None
            ),
            "notifications_section": (
                messaging_status.notifications_section(start) if sees_notifications else None
            ),
            "row_limit": messaging_status.RECENT_ROWS,
        }
        return TemplateResponse(request, "admin/notifications/messaging_status.html", context)
