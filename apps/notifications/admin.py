from typing import Any

from django.contrib import admin
from django.db.models import QuerySet
from django.http import HttpRequest
from django.template.defaultfilters import linebreaksbr
from django.utils import timezone
from django.utils.html import format_html, strip_tags
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin

from apps.core.admin import detail_fields
from apps.core.formatting import format_jalali, to_latin_digits, to_persian_digits
from apps.notifications.models import ConfirmationSweep, Notification


@admin.register(Notification)
class NotificationAdmin(ModelAdmin):
    search_fields = ("=order__order_number", "recipient")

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
        return to_persian_digits(obj.attempts)

    @admin.display(
        description=Notification._meta.get_field("smtp_code").verbose_name, ordering="smtp_code"
    )
    def smtp_shown(self, obj: Notification) -> str:
        return to_persian_digits(obj.smtp_code) if obj.smtp_code else "—"

    @admin.display(description=_("تلاش بعدی"))
    def next_send(self, obj: Notification) -> str:
        due = obj.next_attempt_at
        if obj.status == Notification.Status.PENDING and obj.channel == Notification.Channel.EMAIL:
            sweep = ConfirmationSweep.objects.filter(pk=1).first()
            if sweep and sweep.quota_wait_until and sweep.quota_wait_until > timezone.now():
                due = max(due, sweep.quota_wait_until) if due else sweep.quota_wait_until
        if not due:
            return "—"
        moment = (
            format_jalali(due) + "، " + to_persian_digits(timezone.localtime(due).strftime("%H:%M"))
        )
        return format_html('<span class="panel-date">{}</span>', moment)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Notification | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Notification | None = None) -> bool:
        return False
