from typing import Any, cast

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import QuerySet, Subquery
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed, HttpResponseRedirect
from django.template.defaultfilters import linebreaksbr
from django.template.response import TemplateResponse
from django.urls import URLPattern, path
from django.utils import timezone
from django.utils.html import format_html, strip_tags
from django.utils.translation import gettext_lazy as _

from apps.accounts.models import User
from apps.core.admin import NOTHING, detail_fields
from apps.core.admin_lists import ListPageMixin
from apps.core.admin_return import MissingRecordMixin
from apps.core.formatting import panel_moment, to_latin_digits, to_panel_digits
from apps.notifications import status as messaging_status
from apps.notifications.models import ConfirmationSweep, Notification


@admin.register(Notification)
class NotificationAdmin(MissingRecordMixin, ListPageMixin):
    search_fields = ("=order__order_number", "recipient")
    search_help_text = _("شماره‌ی سفارش یا گیرنده")
    palette_private = True
    empty_text = _(
        "پیام‌های هر سفارش، مثل تأیید پرداخت و تحویل، پس از ثبت سفارش در این فهرست می‌آید."
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[Notification]:
        # Every waiting email shows when the quota lets it go; reading that with the rows
        # keeps the list at one query however many are waiting.
        return (
            super()
            .get_queryset(request)
            .annotate(
                quota_wait_until=Subquery(
                    ConfirmationSweep.objects.filter(pk=1).values("quota_wait_until")[:1]
                )
            )
        )

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[Notification], search_term: str
    ) -> tuple[QuerySet[Notification], bool]:
        return super().get_search_results(request, queryset, to_latin_digits(search_term))

    list_display = (
        "order_shown",
        "template_name",
        "channel",
        "recipient",
        "status_pill",
        "attempts_shown",
        "next_send",
        "error_shown",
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

    @admin.display(description=_("سفارش"), ordering="order")
    def order_shown(self, obj: Notification) -> str:
        return f"{_('سفارش')} {to_panel_digits(obj.order.order_number)}"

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

    # One column for what went wrong: the two codes are empty on every message that was sent.
    @admin.display(
        description=Notification._meta.get_field("last_error_class").verbose_name,
        ordering="last_error_class",
    )
    def error_shown(self, obj: Notification) -> str:
        if not obj.last_error_class and not obj.smtp_code:
            return NOTHING
        if not obj.smtp_code:
            return format_html("<bdi>{}</bdi>", obj.last_error_class)
        return format_html(
            "<bdi>{}</bdi> <small>{}: <bdi>{}</bdi></small>",
            obj.last_error_class,
            Notification._meta.get_field("smtp_code").verbose_name,
            to_panel_digits(obj.smtp_code),
        )

    @admin.display(description=_("تلاش بعدی"))
    def next_send(self, obj: Notification) -> str:
        due = obj.next_attempt_at
        if obj.status == Notification.Status.PENDING and obj.channel == Notification.Channel.EMAIL:
            wait = getattr(obj, "quota_wait_until", None)
            if wait and wait > timezone.now():
                due = max(due, wait) if due else wait
        if not due:
            return NOTHING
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
