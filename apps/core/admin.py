import re
from typing import Any

from django.contrib import admin, messages
from django.contrib.admin.utils import lookup_field
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from apps.core.admin_lists import ListPageMixin
from apps.core.admin_return import MissingRecordMixin
from apps.core.email_log import fingerprint
from apps.core.formatting import panel_decimal, panel_moment, to_panel_digits
from apps.core.models import MailAttempt, SmsAttempt
from apps.core.sms_log import normalize_mobile, phone_fingerprint

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
# An empty cell of a wide table; on a phone, where each value names itself, it is left out.
NOTHING = format_html('<span class="is-nothing">{}</span>', "—")


class RecordPageMixin(MissingRecordMixin):
    """The page of one row that is only read: `record_fields` in that order, what happened first.
    A fact the row does not have is left out, so no line says «—»."""

    record_fields: tuple[str, ...] = ()

    def get_fields(self, request: HttpRequest, obj: Any = None) -> Any:
        return [
            name
            for name in self.record_fields
            if obj is None or lookup_field(name, obj, self)[2] not in (None, "", "—", NOTHING)
        ]

    def get_readonly_fields(self, request: HttpRequest, obj: Any = None) -> Any:
        return self.record_fields


def _searched(request: HttpRequest, recipient: str) -> HttpResponse:
    """A log searched for one recipient, by the fingerprint alone, with its filters kept."""
    params = request.GET.copy()
    for gone in ("q", "p", "all"):
        params.pop(gone, None)
    if recipient:
        params["q"] = recipient
    return HttpResponseRedirect(request.path + (f"?{params.urlencode()}" if params else ""))


class LogSearchMixin(ListPageMixin):
    """A log is searched by the fingerprint of an address or a number, never by the thing itself.

    One typed into the address of the list by hand finds nothing, and no link, form or box of the
    page repeats it.
    """

    searches_fingerprints = True

    def get_queryset(self, request: HttpRequest) -> QuerySet[Any]:
        queryset: QuerySet[Any] = super().get_queryset(request)
        return queryset.none() if getattr(request, "_not_a_fingerprint", False) else queryset

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        typed = request.GET.getlist("q")
        if typed and typed != [""] and not (len(typed) == 1 and _HEX64.fullmatch(typed[0])):
            cleaned = request.GET.copy()
            cleaned.pop("q", None)
            cleaned._mutable = False
            cast_req: Any = request
            cast_req.GET = cleaned
            cast_req._not_a_fingerprint = True
        return super().changelist_view(request, extra_context)

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[Any], search_term: str
    ) -> tuple[QuerySet[Any], bool]:
        if search_term:
            queryset = queryset.filter(recipient_hash=search_term)
        return queryset, False


@admin.register(MailAttempt)
class MailAttemptAdmin(RecordPageMixin, LogSearchMixin):
    list_display = ("requested_at", "status_pill", "template", "smtp_shown")
    list_filter = ("status", "template")
    counted_noun = _("ایمیل")
    search_fields = ("recipient_hash",)
    palette_private = True
    empty_title = _("هنوز ایمیلی فرستاده نشده است")
    empty_text = _("هر ایمیلی که فروشگاه بفرستد، با نتیجه‌ی ارسالش اینجا ثبت می‌شود.")
    # The recipient's fingerprint and the raw exception class stay stored for debugging; an
    # admin can neither read nor act on them.
    record_fields = (
        "status_pill",
        "template",
        "requested_at",
        "completed_shown",
        "smtp_shown",
        "id_shown",
    )
    change_list_template = "admin/core/mailattempt/change_list.html"
    actions = None

    # The five status tones, as a plain column: the panel's CSS hides every `status_label`
    # column on a phone. An unclear result, a refusal or a cap is a problem to look at.
    @admin.display(description=_("نتیجه"), ordering="status")
    def status_pill(self, obj: MailAttempt) -> str:
        tones: dict[str, str] = {
            MailAttempt.Status.IN_FLIGHT: "progress",
            MailAttempt.Status.ACCEPTED: "done",
            MailAttempt.Status.REJECTED: "problem",
            MailAttempt.Status.UNCERTAIN: "problem",
            MailAttempt.Status.BLOCKED: "problem",
        }
        tone = tones.get(obj.status, "closed")
        return format_html(
            '<span class="panel-pill" data-tone="{}">{}</span>', tone, obj.get_status_display()
        )

    @admin.display(description=_("شناسه"))
    def id_shown(self, obj: MailAttempt) -> str:
        return to_panel_digits(obj.pk)

    @admin.display(description=_("زمان درخواست"), ordering="created_at")
    def requested_at(self, obj: MailAttempt) -> str:
        return panel_moment(obj.created_at, seconds=True)

    @admin.display(description=_("زمان ثبت نتیجه"))
    def completed_shown(self, obj: MailAttempt) -> str:
        return panel_moment(obj.completed_at, seconds=True) if obj.completed_at else ""

    @admin.display(description=_("کد پاسخ SMTP"), ordering="smtp_code")
    def smtp_shown(self, obj: MailAttempt) -> str:
        return NOTHING if obj.smtp_code is None else to_panel_digits(obj.smtp_code)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: MailAttempt | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: MailAttempt | None = None) -> bool:
        return False

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        if request.method == "POST" and "recipient" in request.POST:
            if not self.has_view_permission(request):
                raise PermissionDenied
            address = request.POST["recipient"].strip().lower()
            if not address:
                return _searched(request, "")
            try:
                validate_email(address)
            except ValidationError:
                messages.error(request, _("نشانی ایمیل را کامل وارد کنید."))
                return _searched(request, "")
            return _searched(request, fingerprint(address))
        return super().changelist_view(request, extra_context)


@admin.register(SmsAttempt)
class SmsAttemptAdmin(RecordPageMixin, LogSearchMixin):
    list_display = (
        "requested_at",
        "status_pill",
        "delivery_pill",
        "kind",
        "mode",
        "cost_shown",
        "http_shown",
    )
    list_filter = ("status", "delivery_state", "kind", "mode")
    main_filters = ("status__exact", "delivery_state__exact")
    counted_noun = _("پیامک")
    search_fields = ("recipient_hash",)
    palette_private = True
    empty_title = _("هنوز پیامکی فرستاده نشده است")
    empty_text = _("هر پیامکی که فروشگاه بفرستد، با نتیجه‌ی ارسالش اینجا ثبت می‌شود.")
    record_fields = (
        "status_pill",
        "delivery_pill",
        "kind",
        "mode",
        "requested_at",
        "completed_shown",
        "delivery_at_shown",
        "cost_shown",
        "http_shown",
        "provider_status_shown",
        "message_id_shown",
        "id_shown",
    )
    change_list_template = "admin/core/smsattempt/change_list.html"
    actions = None

    def get_search_fields(self, request: HttpRequest) -> tuple[str, ...]:
        # A number half hidden elsewhere in the panel is not to be tried out here.
        return self.search_fields if request.user.has_perm("accounts.view_user") else ()

    @admin.display(description=_("شناسه"))
    def id_shown(self, obj: SmsAttempt) -> str:
        return to_panel_digits(obj.pk)

    @admin.display(description=_("زمان ثبت نتیجه"))
    def completed_shown(self, obj: SmsAttempt) -> str:
        return panel_moment(obj.completed_at, seconds=True) if obj.completed_at else ""

    @admin.display(description=_("زمان تحویل"))
    def delivery_at_shown(self, obj: SmsAttempt) -> str:
        return panel_moment(obj.delivery_at) if obj.delivery_at else ""

    @admin.display(description=_("کد پاسخ SMS.ir"))
    def provider_status_shown(self, obj: SmsAttempt) -> str:
        return "" if obj.provider_status is None else to_panel_digits(obj.provider_status)

    @admin.display(description=_("شناسه‌ی پیامک"))
    def message_id_shown(self, obj: SmsAttempt) -> str:
        return "" if obj.message_id is None else to_panel_digits(obj.message_id)

    @admin.display(description=_("نتیجه"), ordering="status")
    def status_pill(self, obj: SmsAttempt) -> str:
        tones: dict[str, str] = {
            SmsAttempt.Status.IN_FLIGHT: "progress",
            SmsAttempt.Status.ACCEPTED: "done",
            SmsAttempt.Status.REJECTED: "problem",
            SmsAttempt.Status.UNCERTAIN: "problem",
            SmsAttempt.Status.BLOCKED: "problem",
        }
        tone = tones.get(obj.status, "closed")
        return format_html(
            '<span class="panel-pill" data-tone="{}">{}</span>', tone, obj.get_status_display()
        )

    @admin.display(description=_("وضعیت تحویل"), ordering="delivery_state")
    def delivery_pill(self, obj: SmsAttempt) -> str:
        if obj.delivery_state is None:
            return NOTHING
        tones: dict[int, str] = {
            SmsAttempt.DeliveryState.DELIVERED: "done",
            SmsAttempt.DeliveryState.PROCESSING: "progress",
            SmsAttempt.DeliveryState.REACHED_TELECOM: "progress",
            SmsAttempt.DeliveryState.UNDELIVERED: "problem",
            SmsAttempt.DeliveryState.NOT_REACHED_TELECOM: "problem",
            SmsAttempt.DeliveryState.FAILED: "problem",
            SmsAttempt.DeliveryState.BLACKLISTED: "attention",
        }
        tone = tones.get(obj.delivery_state, "closed")
        return format_html(
            '<span class="panel-pill" data-tone="{}">{}</span>',
            tone,
            obj.get_delivery_state_display(),
        )

    @admin.display(description=_("زمان درخواست"), ordering="created_at")
    def requested_at(self, obj: SmsAttempt) -> str:
        return panel_moment(obj.created_at, seconds=True)

    @admin.display(description=_("هزینه (اعتبار)"), ordering="cost")
    def cost_shown(self, obj: SmsAttempt) -> str:
        return NOTHING if obj.cost is None else panel_decimal(obj.cost)

    @admin.display(description=_("کد پاسخ HTTP"), ordering="http_status")
    def http_shown(self, obj: SmsAttempt) -> str:
        return NOTHING if obj.http_status is None else to_panel_digits(obj.http_status)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: SmsAttempt | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: SmsAttempt | None = None) -> bool:
        return False

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        if request.method == "POST" and "recipient" in request.POST:
            if not (self.has_view_permission(request) and self.get_search_fields(request)):
                raise PermissionDenied
            raw = request.POST["recipient"].strip()
            if not raw:
                return _searched(request, "")
            if not normalize_mobile(raw):
                messages.error(request, _("شماره‌ی موبایل را کامل وارد کنید."))
                return _searched(request, "")
            return _searched(request, phone_fingerprint(raw))
        return super().changelist_view(request, extra_context)
