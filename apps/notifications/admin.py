import re
from datetime import datetime
from typing import Any, cast

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed, HttpResponseRedirect
from django.template.defaultfilters import linebreaksbr
from django.template.response import TemplateResponse
from django.urls import URLPattern, path
from django.utils import timezone
from django.utils.html import format_html, format_html_join, strip_tags
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.accounts.models import User
from apps.core import workers
from apps.core.admin import NOTHING, RecordPageMixin
from apps.core.admin_lists import ListPageMixin
from apps.core.formatting import panel_moment, to_latin_digits, to_panel_digits
from apps.core.templatetags.fa import text_direction
from apps.notifications import status as messaging_status
from apps.notifications.models import MAYBE_SENT, Notification

# What the sender leaves in `last_error_class`, in words. The code itself is on the message's page.
_REASONS: dict[str, Any] = {
    "superseded": _("وضعیت سفارش عوض شد و دیگر لازم نبود این پیام فرستاده شود."),
    "binding_changed": _("مشتری حساب تلگرامش را عوض کرده یا اتصالش را قطع کرده است."),
    "TelegramError 400": _("ربات نمی‌تواند به این مشتری پیام بدهد."),
    "TelegramError 403": _("ربات نمی‌تواند به این مشتری پیام بدهد."),
    "TelegramError network": _("تلگرام پاسخ نداد."),
    "SMTPRecipientsRefused": _("سرویس ایمیل این نشانی را نپذیرفت."),
}
# A web address or a @name keeps its own order inside a Persian line.
_LATIN_RUN = re.compile(r"(https?://[^\s<]+|@\w+)")


def _moment(value: datetime | None) -> Any:
    if not value:
        return NOTHING
    return format_html('<span class="panel-date">{}</span>', panel_moment(value))


def _reason(message: Notification) -> Any:
    error = message.last_error_class
    if not error and not message.smtp_code:
        return ""
    if error.endswith(MAYBE_SENT):
        return _("پاسخ سرویس ارسال به ما نرسید و معلوم نیست پیام رسیده باشد.")
    if error in _REASONS:
        return _REASONS[error]
    if error.startswith("TelegramError"):
        return _("تلگرام پیام را نپذیرفت.")
    # An answer has a code, and `SMTPException` is the shop's own word for a refusal.
    if message.smtp_code or error == "SMTPException":
        return _("سرویس ایمیل پیام را نپذیرفت.")
    return _("ارتباط با سرویس ایمیل برقرار نشد.")


class PeriodFilter(admin.SimpleListFilter):
    """The periods of the status page: a count there opens the messages it counted."""

    title = _("دوره")
    parameter_name = "period"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        return [(key, label) for key, (label, _days) in messaging_status.PERIODS.items()]

    def queryset(
        self, request: HttpRequest, queryset: QuerySet[Notification]
    ) -> QuerySet[Notification]:
        key = self.value()
        if key not in messaging_status.PERIODS:
            return queryset
        start = messaging_status.period_start(key, timezone.now())
        return queryset.filter(messaging_status.in_period(start))


@admin.register(Notification)
class NotificationAdmin(RecordPageMixin, ListPageMixin):
    search_fields = ("=order__order_number", "recipient")
    search_help_text = _("شماره‌ی سفارش یا گیرنده")
    palette_private = True
    empty_title = _("هنوز پیامی فرستاده نشده است")
    empty_text = _("پیام‌های هر سفارش، مثل تأیید پرداخت و تحویل، اینجا ثبت می‌شود.")

    # The last order's message is what brings somebody here.
    ordering = ("-created_at", "-pk")

    def get_queryset(self, request: HttpRequest) -> QuerySet[Notification]:
        # Read with the rows, so the list stays at one query however many are waiting.
        return messaging_status.with_due_at(super().get_queryset(request))

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[Notification], search_term: str
    ) -> tuple[QuerySet[Notification], bool]:
        return super().get_search_results(request, queryset, to_latin_digits(search_term))

    list_display = (
        "order_shown",
        "template_name",
        "channel",
        "recipient",
        "status_shown",
        "created_shown",
        "next_send",
    )
    list_filter = ("status", "channel", "template_name", PeriodFilter)
    main_filters = ("status__exact", "template_name__exact")
    # What happened to the message and whose it is, then the message, then the codes. The dedupe key
    # and the HTML source are plumbing.
    record_fields = (
        "status_pill",
        "error_shown",
        "order",
        "recipient_shown",
        "chat_id",
        "template_name",
        "channel",
        "subject",
        "message_text",
        "created_shown",
        "next_send",
        "last_attempt_shown",
        "sent_shown",
        "attempts_shown",
        "error_code",
        "smtp_shown",
        "id_shown",
    )

    def get_fields(self, request: HttpRequest, obj: Any = None) -> Any:
        # Django links the order for everybody; who may not open it reads its number.
        fields = super().get_fields(request, obj)
        if request.user.has_perm("orders.view_order"):
            return fields
        return ["order_shown" if name == "order" else name for name in fields]

    def get_readonly_fields(self, request: HttpRequest, obj: Any = None) -> Any:
        return (*super().get_readonly_fields(request, obj), "order_shown")

    @admin.display(description=_("متن پیام"))
    def message_text(self, obj: Notification) -> str:
        # As the customer read it: the Telegram markup and email tags gone, the lines kept.
        # Escaped after stripping: what is left of a message is text, never markup.
        text = strip_tags(obj.text_body)
        # Every second piece is a run the pattern caught.
        pieces = [
            format_html("<bdi>{}</bdi>", piece) if number % 2 else piece
            for number, piece in enumerate(_LATIN_RUN.split(text))
        ]
        lines = linebreaksbr(format_html_join("", "{}", ([piece] for piece in pieces)))
        return format_html('<div class="message-text"{}>{}</div>', text_direction(text), lines)

    # The address stands on a Telegram message too, but nothing went to it.
    @admin.display(description=Notification._meta.get_field("recipient").verbose_name)
    def recipient_shown(self, obj: Notification) -> str:
        return obj.recipient if obj.channel == Notification.Channel.EMAIL else ""

    actions = None
    list_select_related = ("order",)

    @admin.display(description=_("سفارش"), ordering="order")
    def order_shown(self, obj: Notification) -> str:
        return f"{_('سفارش')} {to_panel_digits(obj.order.order_number)}"

    # The five status tones, as a plain column: the panel's CSS hides every `status_label`
    # column on a phone.
    # In the list the reason stands under the state it explains; most messages have none.
    @admin.display(description=_("وضعیت"), ordering="status")
    def status_shown(self, obj: Notification) -> str:
        if not (reason := _reason(obj)):
            return self.status_pill(obj)
        return format_html('{}<span class="cell-note">{}</span>', self.status_pill(obj), reason)

    @admin.display(description=_("وضعیت"))
    def status_pill(self, obj: Notification) -> str:
        tones: dict[str, str] = {
            Notification.Status.PENDING: "progress",
            Notification.Status.HELD: "progress",
            Notification.Status.SENT: "done",
            Notification.Status.FAILED: "problem",
        }
        tone, words = tones.get(obj.status, "closed"), obj.get_status_display()
        due = getattr(obj, "due_at", None)
        if due and due < timezone.now() - messaging_status.LATE_AFTER:
            tone, words = "attention", gettext("دیر شده")
        return format_html('<span class="panel-pill" data-tone="{}">{}</span>', tone, words)

    @admin.display(
        description=Notification._meta.get_field("attempts").verbose_name, ordering="attempts"
    )
    def attempts_shown(self, obj: Notification) -> str:
        return to_panel_digits(obj.attempts)

    @admin.display(description=_("علت"))
    def error_shown(self, obj: Notification) -> Any:
        reason = _reason(obj)
        if obj.status != Notification.Status.FAILED or obj.last_error_class == "superseded":
            return reason
        if obj.channel == Notification.Channel.TELEGRAM:
            then = _("اگر مشتری ایمیل داشته باشد، همین پیام با ایمیل فرستاده می‌شود.")
        # That one goes to the shop itself.
        elif obj.template_name == Notification.Template.CLAIM:
            return reason
        elif obj.last_error_class.endswith(MAYBE_SENT):
            return reason
        else:
            then = _("این ایمیل به مشتری نرسید. راه تماس با او در صفحه‌ی سفارش است.")
        return format_html("{}<small>{}</small>", reason, then)

    # For whoever looks after the server; an operator reads the sentence.
    @admin.display(description=Notification._meta.get_field("last_error_class").verbose_name)
    def error_code(self, obj: Notification) -> str:
        return format_html("<bdi>{}</bdi>", obj.last_error_class) if obj.last_error_class else ""

    @admin.display(description=Notification._meta.get_field("smtp_code").verbose_name)
    def smtp_shown(self, obj: Notification) -> str:
        return to_panel_digits(obj.smtp_code) if obj.smtp_code else ""

    @admin.display(description=_("زمان ثبت"), ordering="created_at")
    def created_shown(self, obj: Notification) -> str:
        return _moment(obj.created_at)

    @admin.display(description=_("تلاش بعدی"), ordering="due_at")
    def next_send(self, obj: Notification) -> str:
        return _moment(getattr(obj, "due_at", None))

    @admin.display(description=Notification._meta.get_field("last_attempt_at").verbose_name)
    def last_attempt_shown(self, obj: Notification) -> str:
        return _moment(obj.last_attempt_at)

    @admin.display(description=Notification._meta.get_field("sent_at").verbose_name)
    def sent_shown(self, obj: Notification) -> str:
        return _moment(obj.sent_at)

    @admin.display(description=_("شناسه"))
    def id_shown(self, obj: Notification) -> str:
        return to_panel_digits(obj.pk)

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
        if not workers.opens_sending_page(user):
            raise PermissionDenied
        sees_email = user.has_perm("core.view_mailattempt")
        sees_sms = user.has_perm("core.view_smsattempt")
        sees_notifications = user.has_perm("notifications.view_notification")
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
                messages.info(
                    request,
                    _("هنوز سرویس ایمیل یا پیامکی روی سرور تنظیم نشده است."),
                )
            elif not outcome["queued"] and not outcome["failed"]:
                messages.info(
                    request,
                    _(
                        "یک به‌روزرسانی همین الان شروع شده است. یک دقیقه‌ی دیگر "
                        "دوباره امتحان کنید."
                    ),
                )
            elif outcome["queued"] and workers.is_off(workers.ORDERS):
                messages.warning(
                    request,
                    _(
                        "برنامه‌ی کارهای خودکار فروشگاه خاموش است. وقتی روشنش کنید، "
                        "این به‌روزرسانی هم انجام می‌شود."
                    ),
                )
            elif outcome["queued"] and not outcome["failed"]:
                messages.info(
                    request,
                    _("به‌روزرسانی شروع شد. چند ثانیه‌ی دیگر صفحه را دوباره باز کنید."),
                )
            elif outcome["queued"] and outcome["failed"]:
                messages.warning(
                    request,
                    _("به‌روزرسانی فقط برای بعضی بخش‌ها شروع شد. وضعیت هر بخش را ببینید."),
                )
            else:
                messages.error(
                    request,
                    _("به‌روزرسانی شروع نشد. کمی بعد دوباره امتحان کنید."),
                )
            target = (
                request.path
                if not raw_period or raw_period not in messaging_status.PERIODS
                else f"{request.path}?period={period}"
            )
            return HttpResponseRedirect(target)
        base = self.admin_site.each_context(request)
        now = timezone.now()
        start = messaging_status.period_start(period, now)
        context: dict[str, Any] = {
            **base,
            "opts": self.opts,
            "title": _("وضعیت ارسال‌ها"),
            "periods": [(key, label) for key, (label, _days) in messaging_status.PERIODS.items()],
            "period": period,
            "start": start,
            "background": messaging_status.background_section(user, now),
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
                messaging_status.notifications_section(period, start, now)
                if sees_notifications
                else None
            ),
            "row_limit": messaging_status.RECENT_ROWS,
        }
        return TemplateResponse(request, "admin/notifications/messaging_status.html", context)
