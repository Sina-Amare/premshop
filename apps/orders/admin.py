"""Read-only purchase records in the existing operator panel."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import urlsplit

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Length
from django.db.models.lookups import GreaterThan
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
    QueryDict,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import path, reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _
from django.views.decorators.debug import sensitive_post_parameters
from unfold.admin import ModelAdmin

from apps.accounts.models import User
from apps.accounts.validators import phone_search_term
from apps.catalog.models import MAX_PLAN_DAYS, Plan, Product, SupplierItem
from apps.core import workers
from apps.core.admin_lists import PanelChangeList
from apps.core.admin_return import MissingRecordMixin, place_name
from apps.core.admin_site import PanelSearchResult, names
from apps.core.formatting import (
    panel_join,
    panel_moment,
    panel_toman,
    to_latin_digits,
    to_panel_digits,
)
from apps.core.panel_dates import PanelDateField
from apps.core.panel_links import page_address, read_return_to, with_return_to
from apps.core.ratelimit import client_ip
from apps.core.templatetags.fa import panel_name
from apps.orders import holiday, order_page, panel_steps, supply
from apps.orders import report as order_report
from apps.orders.access_log_admin import AccessLogAdmin
from apps.orders.discount_admin import DiscountAdmin
from apps.orders.models import (
    CredentialAccessLog,
    Delivery,
    DiscountCode,
    Holiday,
    Order,
    OrderItem,
    OrderItemEvent,
    OrderSupportIdentifier,
    Review,
)
from apps.orders.review_admin import ReviewAdmin
from apps.orders.selectors import grouped_items, item_numbers
from apps.orders.services import (
    DELIVERY_LINES,
    ITEM_MOVED,
    MAX_DELAY_HOURS,
    PAID_CANCELLATIONS,
    DeliveryLine,
    can_correct_input,
    cancel_paid_item,
    cancel_unpaid_order,
    delay_supply,
    deliver_item,
    delivery_content,
    find_support_order,
    input_escalation_cutoff,
    match_support_token,
    open_claim,
    receive_input,
    refund_amount,
    reject_claim,
    replace_delivery,
    request_input,
    resume_input,
    reveal_claim_detail,
    reveal_customer_input,
    reveal_delivery,
    support_tokens,
    unpaid_cancellation_refusal,
)
from apps.orders.work import expiry_check, order_jobs, stopped_jobs, unmatched_job
from apps.payments.models import Payment, Refund, UnmatchedMoney
from apps.payments.selectors import listed_with, reference_search

admin.site.register(Review, ReviewAdmin)
admin.site.register(DiscountCode, DiscountAdmin)
admin.site.register(CredentialAccessLog, AccessLogAdmin)

_QUEUE_STATES = {
    "unpaid": OrderItem.Status.PENDING_PAYMENT,
    "queued": OrderItem.Status.QUEUED,
    "waiting": OrderItem.Status.AWAITING_INPUT,
    "claims": OrderItem.Status.REPLACEMENT_REQUESTED,
}
# What each tab's oldest work is measured by.
_QUEUE_ORDER = {"waiting": "input_requested_at", "claims": "claimed_at"}


def _owes_refund() -> Exists:
    return Exists(
        Refund.objects.filter(order_item__order_id=OuterRef("pk"), status=Refund.Status.OWED)
    )


# A renewal is the operator's work from payment until delivery; after that it is history.
_RENEWAL_WORK = {
    "renews__isnull": False,
    "status__in": [_QUEUE_STATES["queued"], _QUEUE_STATES["waiting"]],
}


def _has_renewal() -> Exists:
    return Exists(OrderItem.objects.filter(order_id=OuterRef("pk"), **_RENEWAL_WORK))


def queue_overview(user: Any) -> list[dict[str, Any]]:
    """The order work the panel's home counts, by order, each linked to the tab that holds it.
    A count of nothing reads grey, so colour marks only work that exists."""
    items = OrderItem.objects.filter(order_id=OuterRef("pk"))
    flags = {
        # A stopped clock is not late: its time comes back when the holiday ends.
        "late": Exists(
            items.filter(
                status=OrderItem.Status.QUEUED,
                due_at__lte=timezone.now(),
                sla_paused_at__isnull=True,
            )
        ),
        # ADR-0009's seven-day rung: the operator follows up before the final warning.
        "stale": Exists(
            items.filter(
                status=OrderItem.Status.AWAITING_INPUT,
                input_requested_at__lt=input_escalation_cutoff(timezone.now()),
            )
        ),
        **{name: Exists(items.filter(status=state)) for name, state in _QUEUE_STATES.items()},
        "refunds": _owes_refund(),
    }
    counts = Order.objects.aggregate(
        **{name: Count("pk", filter=flag) for name, flag in flags.items()}
    )
    queue = reverse("admin:orders_order_changelist")
    tiles = [
        ("late", _("دیر شده"), "problem", f"{queue}?tab=queued"),
        ("stale", _("بیش از ۷ روز منتظر اطلاعات"), "problem", f"{queue}?tab=waiting"),
        ("queued", _("در صف تحویل"), "progress", f"{queue}?tab=queued"),
        ("claims", _("درخواست تعویض"), "progress", f"{queue}?tab=claims"),
        ("waiting", _("منتظر اطلاعات مشتری"), "attention", f"{queue}?tab=waiting"),
        ("unpaid", _("در انتظار پرداخت"), "attention", f"{queue}?tab=unpaid"),
    ]
    if user.has_perm("payments.view_refund"):
        tiles.append(
            ("refunds", _("بازپرداخت در انتظار واریز"), "attention", f"{queue}?tab=refunds")
        )
    return [
        {
            "key": name,
            "label": label,
            "count": counts[name],
            "tone": tone if counts[name] else "closed",
            "url": url,
        }
        for name, label, tone, url in tiles
    ]


# The words a pressed tab narrows the search for. Other words are looked for everywhere again.
_SEARCH_IN_TAB = "in_tab"


def _typed_order_number(term: str) -> int | None:
    """The number in «۱۰۰۲», «#1002» or «سفارش ۱۰۰۲», None for any other words."""
    digits = re.sub(r"^(?:#|سفارش\s*)+", "", to_latin_digits(term).strip()).strip()
    # Longer ones do not fit the column.
    return int(digits) if re.fullmatch(r"[0-9]{1,18}", digits) else None


def _known_tab(user: Any, value: str) -> str:
    tabs = {*_QUEUE_STATES, "renewals", "all"}
    # Refunds answer only an operator who may see refunds, whatever link was followed.
    if user.has_perm("payments.view_refund"):
        tabs.add("refunds")
    return value if value in tabs else "queued"


def queue_tab(request: HttpRequest) -> str:
    # A search looks through every order: the one a customer asks about may sit in any tab. A tab
    # pressed while the search is on narrows it, since the tab counts what the search found there.
    words = request.GET.get("q", "").strip()
    if words and words != request.GET.get(_SEARCH_IN_TAB, "").strip():
        return "all"
    return _known_tab(request.user, request.GET.get("tab", "queued"))


# What the first row of each tab is, and what an empty tab means.
_TAB_HINTS = {
    "queued": _("نزدیک‌ترین مهلت تحویل بالای فهرست است."),
    "claims": _("قدیمی‌ترین درخواست بالای فهرست است."),
    "refunds": _("قدیمی‌ترین بازپرداخت بالای فهرست است."),
    "waiting": _("قدیمی‌ترین درخواست اطلاعات بالای فهرست است."),
    "unpaid": _("نزدیک‌ترین پایان مهلت پرداخت بالای فهرست است."),
    "renewals": _("جدیدترین سفارش بالای فهرست است."),
    "all": _("جدیدترین سفارش بالای فهرست است."),
}
_TAB_EMPTY = {
    "queued": _("سفارشی در صف تحویل نیست"),
    "claims": _("درخواست تعویضی باز نیست"),
    "refunds": _("بازپرداختی در انتظار واریز نیست"),
    "waiting": _("هیچ سفارشی منتظر اطلاعات مشتری نیست"),
    "unpaid": _("هیچ سفارشی در انتظار پرداخت نیست"),
    "renewals": _("تمدیدی در انتظار تحویل نیست"),
    "all": _("هنوز سفارشی ثبت نشده است"),
}
# The link to the next order of the list the operator is working through.
_NEXT_ORDER = {
    "queued": _("سفارش بعدی در صف تحویل"),
    "claims": _("درخواست تعویض بعدی"),
    "refunds": _("بازپرداخت بعدی"),
    "waiting": _("سفارش بعدی منتظر اطلاعات"),
    "unpaid": _("سفارش بعدی در انتظار پرداخت"),
    "renewals": _("تمدید بعدی"),
}
# The lists that hold unpaid orders, where it matters that nothing cancels them.
_UNPAID_TABS = frozenset({"unpaid", "all"})
# How far «سفارش بعدی» looks: a queue longer than this is worked from its list.
_NEXT_LIMIT = 200


def _is_order_list(address: str) -> bool:
    return urlsplit(address).path == reverse("admin:orders_order_changelist")


def _open_request(field: str) -> Subquery:
    """A fact of the product's last replacement request, which is the open one while it waits."""
    return Subquery(
        OrderItemEvent.objects.filter(
            order_item=OuterRef("pk"), to_status=OrderItem.Status.REPLACEMENT_REQUESTED
        )
        .order_by("-pk")
        .values(field)[:1]
    )


def _with_facts(items: QuerySet[OrderItem]) -> QuerySet[OrderItem]:
    """When and why a replacement was asked for, which a product's own row does not hold."""
    return items.annotate(
        claimed_at=_open_request("created_at"), claim_reason=_open_request("claim_reason")
    )


def _tab_orders(queryset: QuerySet[Order], tab: str) -> QuerySet[Order]:
    """The tab's orders, the most urgent first."""
    if tab == "refunds":
        # Each order once, by its oldest refund still owed.
        return (
            queryset.filter(_owes_refund())
            .annotate(
                queue_first=Min(
                    "items__refund__created_at",
                    filter=Q(items__refund__status=Refund.Status.OWED),
                )
            )
            .order_by("queue_first", "pk")
        )
    if tab == "renewals":
        return queryset.filter(_has_renewal())
    if tab not in _QUEUE_STATES:
        return queryset
    state = _QUEUE_STATES[tab]
    queryset = queryset.filter(
        Exists(OrderItem.objects.filter(order_id=OuterRef("pk"), status=state))
    )
    if tab == "unpaid":
        return queryset.order_by("unpaid_expires_at", "pk")
    if tab == "queued":
        # Running clocks lead; a holiday's stopped ones follow, by their own deadlines.
        queued_now = Q(items__status=state)
        return queryset.annotate(
            running_first=Min(
                "items__due_at", filter=queued_now & Q(items__sla_paused_at__isnull=True)
            ),
            paused_first=Min(
                "items__due_at", filter=queued_now & Q(items__sla_paused_at__isnull=False)
            ),
        ).order_by(
            F("running_first").asc(nulls_last=True), F("paused_first").asc(nulls_last=True), "pk"
        )
    # Each order once, by the product that has waited longest.
    first = (
        OrderItem.objects.filter(order_id=OuterRef("pk"), status=state)
        .annotate(claimed_at=_open_request("created_at"))
        .order_by(F(_QUEUE_ORDER[tab]).asc(nulls_last=True))
        .values(_QUEUE_ORDER[tab])[:1]
    )
    return queryset.annotate(queue_first=Subquery(first)).order_by(
        F("queue_first").asc(nulls_last=True), "pk"
    )


def _tab_items(items: QuerySet[OrderItem], tab: str) -> QuerySet[OrderItem]:
    """The products a tab is about, in the order its rows list them."""
    if tab == "refunds":
        return items.filter(refund__status=Refund.Status.OWED)
    if tab == "renewals":
        return items.filter(**_RENEWAL_WORK)
    if tab not in _QUEUE_STATES:
        return items
    items = items.filter(status=_QUEUE_STATES[tab])
    if tab == "unpaid":
        return items
    if tab == "queued":
        return items.order_by(
            Case(When(sla_paused_at__isnull=True, then=0), default=1),
            F("due_at").asc(nulls_last=True),
            "pk",
        )
    return items.order_by(F(_QUEUE_ORDER[tab]).asc(nulls_last=True), "pk")


class OrderChangeList(PanelChangeList):
    def get_ordering(self, request: HttpRequest, queryset: QuerySet[Order]) -> Any:
        self.tab_ordered = "o" not in request.GET and queue_tab(request) != "all"
        ordering = (
            queryset.query.order_by if self.tab_ordered else super().get_ordering(request, queryset)
        )
        number = _typed_order_number(request.GET.get("q", ""))
        if number is None or "o" in request.GET:
            return ordering
        # A typed number is also part of phone numbers and bank references: its own order leads.
        return [Case(When(order_number=number, then=0), default=1), *ordering]

    def get_ordering_field_columns(self) -> dict[int, str]:
        # A tab with its own order is sorted by no column, so no header may claim it.
        return {} if self.tab_ordered else super().get_ordering_field_columns()

    def get_filters_params(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        result = super().get_filters_params(params)
        result.pop("tab", None)
        result.pop(_SEARCH_IN_TAB, None)
        return result

    def get_results(self, request: HttpRequest) -> None:
        super().get_results(request)
        # What a row's links need and a display method cannot ask for: this account's rights, and
        # this list's own address, so an opened order leads back to the same tab and page.
        rights = self.model_admin.panel_rights(request)
        for order in self.result_list:
            order.panel_rights, order.panel_back = rights, request.get_full_path()

    def url_for_result(self, result: Order) -> str:
        return panel_steps.order_url(result.pk, getattr(result, "panel_back", ""))


# Offered while a title is typed; any other title may be written.
_LINE_TITLES = (
    _("نام کاربری"),
    _("ایمیل"),
    _("رمز عبور"),
    _("کد فعال‌سازی"),
    _("لینک فعال‌سازی"),
    _("کد پشتیبان"),
)


# Each form asks for its words under a name of its own, so its refusal uses that name.
_WORDS_MISSING = {
    "claim": ("note", _("یادداشت را بنویسید.")),
    "reject": ("answer", _("برای مشتری بنویسید چرا درخواست را رد می‌کنید.")),
    "delay": ("note", _("دلیل تأخیر را بنویسید.")),
    "cancel": ("note", _("توضیح لغو را بنویسید.")),
    "request": ("question", _("برای مشتری بنویسید چه چیزی را درست کند.")),
}


def _unfilled(action: str, typed: dict[str, str]) -> dict[str, Any]:
    """What is missing or wrong in the form of an item's action, by box, in the order they
    stand. The services refuse the same, one thing at a time."""
    wrong: dict[str, Any] = {}
    if action == "claim" and not typed["reason"]:
        wrong["reason"] = _("یکی از دلیل‌ها را انتخاب کنید.")
    hours = to_latin_digits(typed.get("hours", "")).strip()
    if action == "delay" and not (
        re.fullmatch(r"[0-9]{1,3}", hours) and 1 <= int(hours) <= MAX_DELAY_HOURS
    ):
        wrong["hours"] = _("مهلت جدید تحویل را انتخاب کنید.")
    box, missing = _WORDS_MISSING.get(action, ("", ""))
    if box and not typed[box].strip():
        wrong[box] = missing
    return wrong


def _drawn_at(request: HttpRequest) -> datetime | None:
    """When the page that offered the new delivery times was drawn. A late product's times count
    from then, so the time that was chosen is the time that is recorded."""
    try:
        return datetime.fromtimestamp(float(request.POST.get("drawn_at", "")), tz=UTC)
    except ValueError, OverflowError, OSError:
        return None


def _expected(request: HttpRequest) -> int:
    try:
        return int(request.POST.get("expected_event_id", ""))
    except ValueError:
        raise ValidationError(ITEM_MOVED) from None


class DeliveryForm(forms.Form):
    expected_event_id = forms.IntegerField(widget=forms.HiddenInput)
    note = forms.CharField(
        label=_("یادداشت برای مشتری"),
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    # The customer reads this date back, so a Gregorian one is refused with its Jalali day named.
    expires_on = PanelDateField(
        gregorian=False,
        label=_("پایان اشتراک"),
        required=False,
        help_text=_("اگر پایان ندارد، خالی بگذارید."),
    )
    actual_cost = forms.DecimalField(
        label=_("قیمت تأمین واقعی (تومان)"),
        max_digits=12,
        decimal_places=0,
        min_value=0,
        error_messages={"min_value": _("صفر یا عددی بزرگ‌تر وارد کنید.")},
        widget=forms.TextInput(
            attrs={"dir": "ltr", "inputmode": "numeric", "data-format": "number", "data-money": ""}
        ),
    )

    def __init__(
        self, *args: Any, warranty: str | None = None, replacement: bool = False, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self.warranty = warranty
        if replacement:
            # A replacement adds to what supply already cost; the service sums them.
            self.fields["actual_cost"].label = _("قیمت تأمین محصول جدید (تومان)")
        for n in range(DELIVERY_LINES):
            number = to_panel_digits(n + 1)
            self.fields[f"title_{n}"] = forms.CharField(
                label=_("عنوان %(n)s") % {"n": number},
                required=False,
                max_length=100,
                widget=forms.TextInput(attrs={"list": "delivery-titles", "autocomplete": "off"}),
            )
            self.fields[f"value_{n}"] = forms.CharField(
                label=_("مقدار %(n)s") % {"n": number},
                required=False,
                max_length=2000,
                widget=forms.TextInput(
                    attrs={
                        "dir": "ltr",
                        "autocomplete": "off",
                        "autocapitalize": "off",
                        "spellcheck": "false",
                    }
                ),
            )
        # As they stand on the page, so the first refused one is the first the operator meets.
        lines = [f"{part}_{n}" for n in range(DELIVERY_LINES) for part in ("title", "value")]
        self.order_fields(["expected_event_id", *lines, "note", "expires_on", "actual_cost"])

    def lines(self) -> list[tuple[forms.BoundField, forms.BoundField]]:
        return [(self[f"title_{n}"], self[f"value_{n}"]) for n in range(DELIVERY_LINES)]

    def _check_lines(self) -> None:
        """Every half-filled line at once, each in the box that is empty. The service refuses the
        same, one thing at a time and for the form as a whole."""
        empty = True
        for n in range(DELIVERY_LINES):
            names = (f"title_{n}", f"value_{n}")
            missing = [
                name
                for name in names
                if not self.cleaned_data.get(name) and name not in self.errors
            ]
            empty = empty and len(missing) == 2
            if len(missing) == 1:
                # The title may be one the form came with, so clearing it is a way out too.
                said = (
                    _("مقدار را بنویسید، یا اگر این سطر لازم نیست عنوانش را پاک کنید.")
                    if missing[0] == names[1]
                    else _("عنوان را بنویسید، یا اگر این سطر لازم نیست مقدارش را پاک کنید.")
                )
                self.add_error(missing[0], said)
        if empty:
            self.add_error("title_0", _("دست‌کم یک سطر اطلاعات تحویل بنویسید."))

    def clean(self) -> dict[str, Any]:
        data = self.cleaned_data
        self._check_lines()
        if not self.errors:
            try:
                data["content"] = delivery_content(
                    [
                        DeliveryLine(data[f"title_{n}"], data[f"value_{n}"])
                        for n in range(DELIVERY_LINES)
                    ],
                    data["note"],
                    data["expires_on"],
                    self.warranty,
                )
            except ValidationError as error:
                self.add_error("expires_on" if error.code == "expires_on" else None, error)
        return data


def _private(response: HttpResponse) -> HttpResponse:
    # Deliberately send identity to bypass Django gzip despite RFC 9110's SHOULD NOT.
    response["Content-Encoding"] = "identity"
    response["X-Robots-Tag"] = "noindex, nofollow"
    # Never no-referrer: every panel page posts, signing out among it, and under that the
    # browser sends Origin: null, which Django's CSRF check refuses.
    response["Referrer-Policy"] = "same-origin"
    return response


@admin.register(Order)
class OrderAdmin(MissingRecordMixin, ModelAdmin):
    # Never a filter in the address: each opens something outside the panel, and a prefix that
    # matches or does not would give one away character by character.
    SECRET_LOOKUPS = frozenset({"tracking_token", "submission_digest", "checkout_id"})
    # The same for a customer's contacts, unless this account may see customers.
    CONTACT_LOOKUPS = frozenset({"placement_email", "placement_phone"})

    change_form_template = "admin/orders/order/change_form.html"
    change_list_template = "admin/orders/order/change_list.html"
    list_display = ("number", "customer", "queue_work", "next_action")
    list_per_page = 25
    list_max_show_all = 0
    show_full_result_count = False
    search_fields = ("=order_number", "user__phone", "user__email")
    search_help_text = _("سفارش، مشتری یا محصول")
    palette_private = True
    ordering = ("-created_at", "-pk")
    actions = None
    # A row's link carries the list's address in return_to, which every page after it reads.
    preserve_filters = False
    # An order is a record: its page is a template of its own, not a form of fields.
    fields = readonly_fields = ("number",)

    def lookup_allowed(self, lookup: str, value: Any, request: HttpRequest) -> bool:
        field = lookup.split("__", 1)[0]
        if field in self.SECRET_LOOKUPS or (
            field in self.CONTACT_LOOKUPS and not request.user.has_perm("accounts.view_user")
        ):
            return False
        return super().lookup_allowed(lookup, value, request)

    def get_urls(self) -> Any:
        return [
            path(
                "<int:order_id>/cancel/",
                self.admin_site.admin_view(self.cancel_unpaid_view),
                name="orders_order_cancel_unpaid",
            ),
            path(
                "<int:order_id>/support/match/",
                self.admin_site.admin_view(self.support_match_view),
                name="orders_order_support_match",
            ),
            path(
                "<int:order_id>/items/<int:item_id>/input/<str:action>/",
                self.admin_site.admin_view(self.input_action_view),
                name="orders_order_input_action",
            ),
            path(
                "<int:order_id>/items/<int:item_id>/customer-input/reveal/",
                self.admin_site.admin_view(self.reveal_view),
                {"target": "customer_input"},
                name="orders_order_reveal_customer_input",
            ),
            path(
                "<int:order_id>/items/<int:item_id>/claim-detail/reveal/",
                self.admin_site.admin_view(self.reveal_view),
                {"target": "claim_detail"},
                name="orders_order_reveal_claim_detail",
            ),
            path(
                "<int:order_id>/items/<int:item_id>/delivery/reveal/",
                self.admin_site.admin_view(self.reveal_view),
                {"target": "delivery"},
                name="orders_order_reveal_delivery",
            ),
            path(
                "<int:order_id>/items/<int:item_id>/deliver/",
                self.admin_site.admin_view(self.deliver_view),
                name="orders_order_deliver",
            ),
            path(
                "<int:order_id>/items/<int:item_id>/action/<str:action>/",
                self.admin_site.admin_view(self.item_action_view),
                name="orders_order_item_action",
            ),
            path(
                "holiday/",
                self.admin_site.admin_view(self.holiday_view),
                name="orders_order_holiday",
            ),
            path(
                "support/",
                self.admin_site.admin_view(self.support_lookup_view),
                name="orders_order_support_lookup",
            ),
            path(
                "report/",
                self.admin_site.admin_view(self.report_view),
                name="orders_order_report",
            ),
        ] + super().get_urls()

    @method_decorator(sensitive_post_parameters("support_token"))
    def support_lookup_view(self, request: HttpRequest) -> HttpResponse:
        """A support identifier in, its order out: the order, the customer, the payment.
        What was typed is never echoed, and a miss says why it might have missed."""
        if not self.has_view_permission(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        outcome, order = "", None
        if request.method == "POST":
            tokens = support_tokens(request.POST.get("support_token", ""))
            if not tokens:
                outcome = "invalid"
            else:
                try:
                    order = find_support_order(
                        actor=cast(User, request.user),
                        tokens=tokens,
                        orders=self.get_queryset(request),
                    )
                except ImproperlyConfigured:
                    # As the per-order check: an identifier that cannot be decrypted is no answer.
                    outcome = "unavailable"
                else:
                    outcome = "missing" if order is None else "found"
        context: dict[str, Any] = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": _("جستجو با شناسه‌ی پشتیبانی"),
            "outcome": outcome,
        }
        if order is not None:
            view = panel_steps.order_view(
                order,
                timezone.now(),
                sees_refunds=request.user.has_perm("payments.view_refund"),
            )
            context.update(
                order=order,
                order_href=panel_steps.order_url(order.pk, ""),
                placed=self.placed(order),
                amount=self.amount(order),
                discount=self.discount(order),
                lines=view.lines,
                # As on the order page: the account's name for anyone, its contacts for who may
                # see accounts, and the bank reference for who may see payments.
                sees_account=request.user.has_perm("accounts.view_user"),
                payments=(
                    order.payments.filter(status=Payment.Status.VERIFIED)
                    .select_related("matched_by")
                    .order_by("verified_at")
                    if request.user.has_perm("payments.view_payment")
                    else None
                ),
            )
        return _private(
            render(
                request,
                "admin/orders/support_lookup.html",
                context,
                status=503 if outcome == "unavailable" else 200,
            ),
        )

    def report_view(self, request: HttpRequest) -> HttpResponse:
        """The shop on one page: work waiting, a period's money, its orders by state."""
        if not self.has_view_permission(request):
            raise PermissionDenied
        user = cast(User, request.user)
        key = request.GET.get("period", "")
        key = key if key in order_report.PERIODS else order_report.DEFAULT_PERIOD
        start = order_report.period_start(key, timezone.now())
        orders = self.get_queryset(request)
        sees_money = user.has_perms(["payments.view_payment", "payments.view_refund"])
        unmatched = unmatched_job() if self.panel_rights(request).record_payment else None
        context: dict[str, Any] = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": _("گزارش سفارش‌ها"),
            "periods": [(name, label) for name, (label, _days) in order_report.PERIODS.items()],
            "period": key,
            "start": start,
            "jobs": [
                *stopped_jobs(user, expiry_check(timezone.now())),
                *order_jobs(queue_overview(user)),
                *([unmatched] if unmatched else []),
            ],
            "money": order_report.money(start, orders) if sees_money else None,
            "groups": order_report.grouped_orders(start, orders),
            "products": order_report.top_products(start, orders),
            "row_limit": order_report.GROUP_ROWS,
            # An order opened from here leads back to this period.
            "here": page_address(request),
        }
        for group in context["groups"]:
            group["rows"] = [
                {
                    "order": order,
                    "customer": self.customer(order),
                    "amount": self.amount(order),
                    "placed": self.placed(order),
                    "states": self.item_states(order),
                }
                for order in group.pop("orders")
            ]
        return _private(render(request, "admin/orders/report.html", context))

    def holiday_view(self, request: HttpRequest) -> HttpResponse:
        """State, what pressing would do, a confirm step, then the record of past holidays."""
        holiday.operator(cast(User, request.user))
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        opened = holiday.current()
        latest = Holiday.objects.order_by("-pk").values_list("pk", flat=True).first()
        token = opened.pk if opened is not None else latest
        confirming, error = "", ""
        stale_end = None
        reopened = _("تعطیلات تمام شد و برگشتیم.")
        if request.method == "POST":
            action, step = request.POST.get("action"), request.POST.get("step")
            raw = request.POST.get("expected")
            expected = "" if token is None else str(token)
            if action not in ("start", "end") or step not in ("review", "confirm"):
                return HttpResponseBadRequest()
            try:
                if action == "start" and opened is not None:
                    raise ValidationError(_("تعطیلی قبلاً شروع شده است."))
                if (
                    action != ("end" if opened is not None else "start")
                    or raw is None
                    or to_latin_digits(raw).strip() != expected
                ):
                    raise ValidationError(holiday.STALE)
                if step == "confirm":
                    if action == "start":
                        holiday.start(actor=cast(User, request.user), expected_latest=token)
                        done = str(_("تعطیلی شروع شد."))
                    else:
                        holiday.end(actor=cast(User, request.user), expected_open=cast(int, token))
                        deadlines = _("مهلت جدید هر محصول را در صف سفارش‌ها می‌بینید.")
                        done = f"{reopened} {deadlines}"
                    self.message_user(request, done, messages.SUCCESS)
                    return redirect("admin:orders_order_holiday")
                confirming = action
            except ValidationError as failure:
                error = " ".join(failure.messages)
                if action == "end" and raw is not None:
                    stale_end = to_latin_digits(raw).strip()
        now = timezone.now()
        facts = holiday.summary(now)
        past_holidays = list(
            Holiday.objects.filter(ended_at__isnull=False).select_related("started_by", "ended_by")[
                :10
            ]
        )
        past = [
            {
                "holiday": row,
                "length": panel_steps.duration(
                    (cast(datetime, row.ended_at) - row.started_at).total_seconds()
                ),
            }
            for row in past_holidays
        ]
        if stale_end and any(stale_end == str(row.pk) for row in past_holidays):
            error = str(
                _("تعطیلی دیگری شروع شده است.") if facts["opened"] is not None else reopened
            )
        # A clock that ran out before the holiday is late again at its end; until then no other
        # page calls it late.
        late = facts["late_count"]
        said = (
            ngettext(
                "%(count)s سفارش پیش از تعطیلی دیر شده",
                "%(count)s سفارش پیش از تعطیلی دیر شده",
                late,
            )
            if facts["opened"]
            else ngettext("%(count)s سفارش دیر شده", "%(count)s سفارش دیر شده", late)
        )
        response = render(
            request,
            "admin/orders/holiday.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.opts,
                "title": _("تعطیلی فروشگاه"),
                "facts": facts,
                "late": said % {"count": to_panel_digits(late)} if late else "",
                "elapsed": (
                    panel_steps.duration(facts["elapsed"].total_seconds())
                    if facts["opened"]
                    else ""
                ),
                "token": "" if token is None else token,
                "confirming": confirming,
                "error": error,
                "past": past,
            },
            status=400 if error else 200,
        )
        return _private(response)

    @method_decorator(sensitive_post_parameters("support_token"))
    def support_match_view(self, request: HttpRequest, order_id: int) -> HttpResponse:
        if not self.has_view_permission(request):
            raise PermissionDenied
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        typed = request.POST.get("support_token", "")
        try:
            matched = match_support_token(
                order_id=order.pk, actor=cast(User, request.user), support_token=typed
            )
        except ImproperlyConfigured, OrderSupportIdentifier.DoesNotExist:
            matched = None
        response = render(
            request,
            "admin/orders/support_match.html",
            {
                **self.admin_site.each_context(request),
                **self._ways(request, order.pk),
                "opts": self.opts,
                "order": order,
                "title": _("بررسی شناسه‌ی پشتیبانی"),
                "matched": matched,
                # Nothing to compare is no mismatch: the customer may be the right one.
                "unread": not support_tokens(typed),
            },
            status=503 if matched is None else 200,
        )
        response["Referrer-Policy"] = "same-origin"
        response["X-Robots-Tag"] = "noindex, nofollow"
        return response

    # An address the customer sent by chat; kept out of error reports like a password.
    @method_decorator(sensitive_post_parameters("question", "corrected"))
    def input_action_view(
        self, request: HttpRequest, order_id: int, item_id: int, action: str
    ) -> HttpResponse:
        if not (
            self.has_view_permission(request)
            and request.user.has_perms(["orders.change_order", "orders.change_orderitem"])
        ):
            raise PermissionDenied
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        service = {"request": request_input, "receive": receive_input, "resume": resume_input}.get(
            action
        )
        if service is None:
            raise Http404
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        get_object_or_404(OrderItem.objects.only("pk"), pk=item_id, order_id=order_id)
        typed = {name: request.POST.get(name, "") for name in ("question", "corrected")}
        # The box of each form, and the service's word for it.
        words = {"request": ["question"], "resume": ["corrected"]}.get(action, [])
        wrong = _unfilled(action, typed)
        try:
            if wrong:
                raise ValidationError(list(wrong.values()))
            service(
                order_id=order_id,
                item_id=item_id,
                actor=cast(User, request.user),
                expected_event_id=_expected(request),
                **{name: typed[name] for name in words},
            )
        except ValidationError as error:
            return self._refused(request, order_id, item_id, action, error, wrong, typed)
        self.message_user(
            request,
            (
                _("درخواست اطلاعات ثبت شد. وقتی اطلاعات برسد، مهلت تحویل ادامه پیدا می‌کند.")
                if action == "request"
                else _("دریافت اطلاعات ثبت شد. محصول در صف تحویل است.")
            ),
            messages.SUCCESS,
        )
        return self._to_order(request, order_id, item_id)

    # A claim note may quote an account detail; keep it out of error reports.
    @method_decorator(sensitive_post_parameters("note", "answer"))
    def item_action_view(
        self, request: HttpRequest, order_id: int, item_id: int, action: str
    ) -> HttpResponse:
        """Opens or rejects a warranty claim, records a supply delay, or cancels a paid item
        with its refund, each with a note."""
        if not (
            self.has_view_permission(request)
            and request.user.has_perms(["orders.change_order", "orders.change_orderitem"])
        ):
            raise PermissionDenied
        if request.method == "GET":
            # A refused form stands at this address, and a sign-in leads back to it.
            return self._to_order(request, order_id, item_id)
        if request.method != "POST":
            return HttpResponseNotAllowed(["GET", "POST"])
        actions: dict[str, tuple[Callable[..., OrderItem], Any]] = {
            "claim": (open_claim, _("درخواست تعویض ثبت شد.")),
            "reject": (reject_claim, _("درخواست تعویض رد شد.")),
            "delay": (delay_supply, _("تأخیر ثبت شد. مهلت جدید تحویل: %(due)s")),
            "cancel": (cancel_paid_item, _("خرید این محصول لغو شد.")),
        }
        if action not in actions:
            raise Http404
        if action == "cancel" and not request.user.has_perm("payments.add_refund"):
            raise PermissionDenied
        service, done = actions[action]
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        item = get_object_or_404(
            OrderItem.objects.only("pk", "plan_id"), pk=item_id, order_id=order_id
        )
        typed = {name: request.POST.get(name, "") for name in ("hours", "reason", "answer", "note")}
        wrong = _unfilled(action, typed)
        changes: dict[str, Any] = {}
        try:
            if wrong:
                raise ValidationError(list(wrong.values()))
            if action == "delay":
                changes["hours"] = int(to_latin_digits(typed["hours"]))
                changes["at"] = _drawn_at(request)
            elif action == "reject":
                changes["answer"] = typed["answer"]
            else:
                changes["reason"] = typed["reason"]
            changed = service(
                order_id=order_id,
                item_id=item_id,
                actor=cast(User, request.user),
                expected_event_id=_expected(request),
                note=typed["note"],
                **changes,
            )
        except ValidationError as error:
            return self._refused(request, order_id, item_id, action, error, wrong, typed)
        if action == "delay":
            done = done % {"due": panel_moment(cast(datetime, changed.due_at))}
        self.message_user(request, done, messages.SUCCESS)
        if typed["reason"] == OrderItem.CancelReason.SUPPLY_FAILURE:
            self._say_it_is_still_sold(request, item.plan_id)
        # A request the operator filed is usually answered at once with the right details.
        return self._to_order(request, order_id, item_id, answer="new" if action == "claim" else "")

    @method_decorator(sensitive_post_parameters("note"))
    def cancel_unpaid_view(self, request: HttpRequest, order_id: int) -> HttpResponse:
        if not self.panel_rights(request).act:
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        if request.method == "GET":
            if closed := unpaid_cancellation_refusal(order.items.all()):
                self.message_user(request, closed, messages.WARNING)
                return self._to_order(request, order.pk)
            return self._order_page(request, order, opened="cancel_order")
        note = request.POST.get("note", "")
        wrong = {} if note.strip() else {"note": _("دلیل لغو را بنویسید.")}
        try:
            if wrong:
                raise ValidationError(list(wrong.values()))
            cancel_unpaid_order(order_id=order.pk, actor=cast(User, request.user), note=note)
        except ValidationError as error:
            return self._refused(
                request, order.pk, None, "cancel_order", error, wrong, {"note": note}
            )
        self.message_user(request, _("سفارش لغو شد."), messages.SUCCESS)
        return self._to_order(request, order.pk)

    def _reason_page(
        self,
        request: HttpRequest,
        order: Order,
        run: Callable[[str], Any],
        *,
        closed: Any,
        missing: Any,
        done: Any,
        **page: Any,
    ) -> HttpResponse:
        """A step on the whole order that asks why: first which order it is and what the press
        does, then the reason, which stays in the order's history."""
        said: dict[str, Any] = {}
        if request.method == "POST":
            note = request.POST.get("note", "")
            said = {"note": note, "focus": "note", "wrong": {}}
            try:
                if not note.strip() and not closed:
                    said["wrong"] = {"note": missing}
                else:
                    run(note)
                    self.message_user(request, done, messages.SUCCESS)
                    return self._to_order(request, order.pk)
            except ValidationError as error:
                said["message"] = " ".join(error.messages)
        return render(
            request,
            "admin/orders/reason.html",
            {
                **self.admin_site.each_context(request),
                **self._ways(request, order.pk),
                "opts": self.opts,
                "order": order,
                "said": said,
                "closed": closed,
                **page,
            },
            status=400 if said else 200,
        )

    def _say_it_is_still_sold(self, request: HttpRequest, plan_id: int) -> None:
        """A supplier that could not deliver may still say it can, and the next customer orders."""
        on_sale = Plan.objects.filter(pk=plan_id, product__status=Product.Status.ACTIVE).first()
        if not (request.user.is_superuser and on_sale is not None and on_sale.is_in_stock):
            return
        self.message_user(
            request,
            format_html(
                '{} <a href="{}">{}</a>',
                _(
                    "این پلن هنوز در سایت فروخته می‌شود. اگر تأمین‌کننده‌اش واقعاً آن را ندارد،"
                    " تأمین‌کننده را عوض کنید یا فروش پلن را ببندید."
                ),
                reverse("admin:catalog_product_supplier_watch_plan", args=[plan_id]),
                _("بررسی تأمین پلن"),
            ),
            messages.WARNING,
        )

    def reveal_view(
        self, request: HttpRequest, order_id: int, item_id: int, target: str
    ) -> HttpResponse:
        # Refused before any lookup, so an unpermitted account cannot tell which orders exist.
        if not (self.has_view_permission(request) and self._sees_items(request)):
            raise PermissionDenied
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        item = get_object_or_404(
            OrderItem.objects.defer("customer_input"), pk=item_id, order_id=order_id
        )
        if request.method == "GET":
            return self._to_order(request, order_id)
        if request.method != "POST":
            return HttpResponseNotAllowed(["GET", "POST"])
        actor, ip = cast(User, request.user), client_ip(request)
        if target == "delivery":
            template, title = "admin/orders/delivery_reveal.html", _("اطلاعات تحویل")
            context: dict[str, Any] = {
                "content": reveal_delivery(order_id=order_id, item_id=item_id, actor=actor, ip=ip)
            }
        elif target == "claim_detail":
            template, title = "admin/orders/claim_detail_reveal.html", _("توضیح مشتری")
            claim_id = self._asked_request(request, item)
            context = {
                "claim_id": claim_id,
                "detail": reveal_claim_detail(
                    order_id=order_id, item_id=item_id, actor=actor, ip=ip, claim_id=claim_id
                ),
            }
        else:
            template, title = "admin/orders/input_reveal.html", _("اطلاعات فعال‌سازی")
            context = {
                "input_value": reveal_customer_input(
                    order_id=order_id, item_id=item_id, actor=actor, ip=ip
                )
            }
        return _private(
            render(
                request,
                template,
                {
                    **self.admin_site.each_context(request),
                    **self._ways(request, order_id, item_id),
                    **context,
                    "title": title,
                    "order": order,
                    "item": item,
                    "item_number": item_numbers([order.pk])[item.pk],
                    "opts": self.opts,
                },
            )
        )

    @staticmethod
    def _asked_request(request: HttpRequest, item: OrderItem) -> int:
        """The replacement request whose words are asked for: the one named, else the last."""
        named = request.POST.get("claim", "")
        if named.isascii() and named.isdigit() and len(named) <= 18:
            return int(named)
        last = item.events.filter(to_status=OrderItem.Status.REPLACEMENT_REQUESTED)
        return last.order_by("-pk").values_list("pk", flat=True).first() or 0

    @method_decorator(sensitive_post_parameters())
    def deliver_view(self, request: HttpRequest, order_id: int, item_id: int) -> HttpResponse:
        """Form, preview, confirm: typed values travel only inside the posted form."""
        if not (
            self.has_view_permission(request)
            and request.user.has_perms(["orders.change_order", "orders.change_orderitem"])
        ):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        item = get_object_or_404(
            OrderItem.objects.defer("customer_input").select_related("plan"),
            pk=item_id,
            order_id=order_id,
        )
        if request.method == "GET":
            return self._order_page(request, order, item_id=item_id, only_with_work=True)
        # deliver (A5) and replace (A10a) are separate services; the address only chooses which
        # one this item's status allows.
        mode = {
            OrderItem.Status.QUEUED: "deliver" if holiday.clock_allows_delivery(item) else "",
            OrderItem.Status.REPLACEMENT_REQUESTED: "replace",
        }.get(cast(OrderItem.Status, item.status), "")
        event_id = item.events.order_by("-pk").values_list("pk", flat=True).first()
        form = self._delivery_form(item, mode, event_id, request.POST)
        step, preview, refusal = request.POST.get("step", ""), None, ""
        if not mode and (step != "confirm" or not form.is_valid()):
            refusal = str(_("الان نمی‌توانید برای این محصول اطلاعات تحویل ثبت کنید."))
        elif form.is_valid():
            content = form.cleaned_data["content"]
            # Without a mode the service refuses it, and says what became of the product.
            if mode and form.cleaned_data["expected_event_id"] != event_id:
                refusal = str(ITEM_MOVED)
            elif step == "preview":
                preview = content
            elif step == "confirm":
                shared = {
                    "order_id": order_id,
                    "item_id": item_id,
                    "actor": cast(User, request.user),
                    "expected_event_id": form.cleaned_data["expected_event_id"],
                    "lines": content.lines,
                    "note": content.note,
                    "expires_at": content.expires_at,
                }
                try:
                    if mode == "replace":
                        replace_delivery(**shared, extra_cost=form.cleaned_data["actual_cost"])
                    else:
                        deliver_item(**shared, actual_cost=form.cleaned_data["actual_cost"])
                except ValidationError as failure:
                    refusal = " ".join(failure.messages)
                else:
                    self.message_user(
                        request,
                        _("تعویض ثبت شد.") if mode == "replace" else _("تحویل ثبت شد."),
                        messages.SUCCESS,
                    )
                    return self._to_order(request, order_id)
        if refusal:
            # On the form, which may be all of the answer that is drawn.
            form.add_error(None, refusal)
        return self._order_page(
            request,
            self._read_again(request, order_id) if refusal else order,
            item_id=item_id,
            status=400 if form.errors else 200,
            delivery_form=form,
            preview=preview,
        )

    @staticmethod
    def _delivery_form(
        item: OrderItem,
        mode: str,
        event_id: int | None,
        data: QueryDict | None,
        titles: Sequence[str] = (),
    ) -> DeliveryForm:
        if mode == "replace":
            expires, cost = item.expires_at, 0
        else:
            days = item.product_snapshot.get("duration_days")
            start = timezone.localdate()
            # A renewal continues the renewed subscription while it still runs, and the renewal
            # bought in its place when this one was paid after its deadline. A cancelled one
            # has no days left to continue.
            ended = [OrderItem.Status.CANCELLED, OrderItem.Status.REFUNDED]
            renewed_end = (
                OrderItem.objects.filter(Q(pk=item.renews_id) | Q(renews_id=item.renews_id))
                .exclude(status__in=ended)
                .aggregate(end=Max("expires_at"))["end"]
                if item.renews_id
                else None
            )
            if renewed_end and renewed_end >= start:
                start = renewed_end
            # An order keeps the length it was bought with, a mistyped one too.
            expires = start + timedelta(days=days) if days and days <= MAX_PLAN_DAYS else None
            # What it costs now: a plan's cost follows its supplier, and the order may be days old.
            cost = int(item.plan.cost_price)
        return DeliveryForm(
            data,
            initial={
                "expected_event_id": event_id,
                "expires_on": expires,
                "actual_cost": str(cost),
                **{f"title_{n}": title for n, title in enumerate(titles[:DELIVERY_LINES])},
            },
            warranty=item.product_snapshot.get("warranty"),
            replacement=mode == "replace",
        )

    def change_view(
        self,
        request: HttpRequest,
        object_id: str,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """An order is read and acted on, never edited: its page is the work that waits on it."""
        order = self.get_object(request, unquote(object_id))
        if request.method == "POST" or not self.has_view_permission(request, order):
            raise PermissionDenied
        if order is None:
            return self._get_obj_does_not_exist_redirect(request, self.opts, object_id)
        asked = request.GET.get("item", "")
        return self._order_page(
            request, order, item_id=int(asked) if re.fullmatch(r"[0-9]{1,18}", asked) else None
        )

    def _read_again(self, request: HttpRequest, order_id: int) -> Order:
        """The order as it is after a refusal, which may have been because it had changed."""
        return self.get_queryset(request).get(pk=order_id)

    def _refused(
        self,
        request: HttpRequest,
        order_id: int,
        item_id: int | None,
        action: str,
        error: ValidationError,
        wrong: dict[str, Any],
        typed: dict[str, str],
    ) -> HttpResponse:
        """The order's page with this form open again, what was typed still in it, and what is
        wrong under its own box, or beside the button where no box is to blame."""
        said = " ".join(error.messages)
        if not wrong and (box := getattr(error, "code", None) or "") in typed:
            wrong = {box: said}
        first = {"claim": "reason", "delay": "hours", "resume": "corrected"}.get(
            action, _WORDS_MISSING.get(action, ("note",))[0]
        )
        return self._order_page(
            request,
            self._read_again(request, order_id),
            item_id=item_id,
            status=400,
            refused={
                **typed,
                "action": action,
                "item": item_id,
                "message": said,
                "focus": next(iter(wrong), first),
                "wrong": wrong,
            },
        )

    def _order_page(
        self,
        request: HttpRequest,
        order: Order,
        *,
        item_id: int | None = None,
        status: int = 200,
        error: Any = "",
        only_with_work: bool = False,
        **typed: Any,
    ) -> HttpResponse:
        """The order from top to bottom: the work that waits on it, open and ready to be done; its
        products; then its requests, its money and its history. Every address of an order's work
        answers with this page: `item_id` is the product the operator came for, and `typed` holds
        the form that was sent and could not be recorded yet."""
        at = timezone.now()
        back = read_return_to(request)
        rights = self.panel_rights(request)
        sees_items = self._sees_items(request)
        sees_account = request.user.has_perm("accounts.view_user")
        view = panel_steps.order_view(order, at, sees_refunds=rights.see_refunds)
        jobs = panel_steps.jobs(view.lines, holiday.current() is not None)
        job = next((job for job in jobs if job.is_about(item_id)), None)
        if only_with_work and job is None:
            # The work this address is about is over, perhaps from another tab or by going back.
            self._say_why_no_work(request, view.lines, item_id)
            return self._to_order(request, order.pk)
        if item_id is not None and job is None:
            # What was typed for a product that waits for nothing any more goes into no other
            # one's form: there, one more press would record it. Only why it was refused is said.
            sent, refused = typed.pop("delivery_form", None), typed.get("refused") or {}
            typed.pop("preview", None)
            if sent is not None:
                error = " ".join(sent.non_field_errors()) or _(
                    "الان نمی‌توانید برای این محصول اطلاعات تحویل ثبت کنید."
                )
            elif refused and refused["action"] != "claim":
                error = typed.pop("refused")["message"]
        job = job or next(iter(jobs), None)

        items = {line.item.pk: line.item for line in view.lines}
        numbers = {pk: place for place, pk in enumerate(sorted(items), 1)}
        events = order_page.order_events(order)
        last_events: dict[int, int] = {}
        for event in events:
            last_events[event.order_item_id] = max(
                event.pk, last_events.get(event.order_item_id, 0)
            )
        requests = order_page.replacement_requests(events, items, numbers)
        can_pay = (job is None or job.kind == "unpaid") and self.can_pay(request, order)
        work = (
            self._open_work(
                request,
                order,
                job,
                rights,
                at=at,
                events=[event for event in events if event.order_item_id == job.line.item.pk],
                back=back,
                typed=typed,
            )
            if job is not None and sees_items
            else {}
        )
        products = (
            order_page.products(
                view.lines, numbers, requests, job, last_events, may_claim=rights.act
            )
            if sees_items
            else []
        )
        if work:
            work["product"] = next(row for row in products if row.is_open)
        # A single product's facts stand in the work itself, so nothing is said twice. Money work
        # holds no details, so a product with some to read keeps its own row.
        in_work = (
            bool(work) and len(products) == 1 and (products[0].in_work or not products[0].readable)
        )
        # Two of one product in an order differ only by their place in it.
        names = {
            pk: (
                gettext("محصول %(number)s، %(product)s، %(plan)s")
                if len(items) > 1
                else "%(product)s"
            )
            % {
                "number": to_panel_digits(numbers[pk]),
                "product": f"\u2068{item.product_snapshot['name']}\u2069",
                "plan": f"\u2068{item.product_snapshot['plan_title']}\u2069",
            }
            for pk, item in items.items()
        }
        refused = typed.get("refused") or {}
        # An unpaid order is cancelled as a whole, also in the minutes between its deadline and
        # the check that closes it.
        cancels_order = rights.act and not unpaid_cancellation_refusal(items.values())
        drawn = [*work.get("forms", ()), *(["cancel_order"] if cancels_order else [])]
        if refused and not (
            any(row.reasons and row.line.item.pk == refused["item"] for row in products)
            if refused["action"] == "claim"
            else refused["action"] in drawn
        ):
            error, refused = refused["message"], {}
        if (sent := typed.get("delivery_form")) is not None and "delivery" not in work:
            error = " ".join(sent.non_field_errors()) or _(
                "الان نمی‌توانید برای این محصول اطلاعات تحویل ثبت کنید."
            )
        money_parts = self._money_parts(request, order, job, can_pay=can_pay, typed=typed)
        error = error or money_parts.pop("money_error", "")
        response = render(
            request,
            self.change_form_template,
            {
                **self.admin_site.each_context(request),
                "opts": self.opts,
                "title": gettext("سفارش %(number)s")
                % {"number": to_panel_digits(order.order_number)},
                "media": DeliveryForm.base_fields["expires_on"].widget.media,
                "original": order,
                "order": order,
                "error": error,
                # By the form it is about, so each form reads its own.
                "refused": {refused["action"]: refused} if refused else {},
                "opened": typed.get("opened", ""),
                "panel": (
                    panel_steps.work_panel(job, rights, can_pay=can_pay)
                    if job is not None
                    else panel_steps.closing_panel(
                        view.lines,
                        rights,
                        back,
                        can_pay=can_pay,
                        money=list(order.unmatched_money.filter(status=UnmatchedMoney.Status.OPEN)),
                    )
                ),
                "job": job,
                "work": work,
                # What waits besides the open work, by name, each a link that opens it.
                "jobs": [
                    {
                        "kind": row.kind,
                        "line": row.line,
                        "name": names[row.line.item.pk] if len(row.lines) == 1 else "",
                        "open": row is job,
                        "url": panel_steps.order_url(order.pk, back, item=row.line.item.pk),
                    }
                    for row in jobs
                ],
                "lines": view.lines,
                "products": [] if in_work else products,
                "many": len(view.lines) > 1,
                # Without the right to see products, still which ones there are and where each
                # stands, as the list says to the same account. No price and no control.
                "plain_lines": [] if sees_items else view.lines,
                # The one being answered stands over its answers, so here are the others.
                "requests": [
                    row
                    for row in (requests if sees_items else [])
                    if work.get("claim") is None or row.event.pk != work["claim"].pk
                ],
                "order_history": order_page.history(events, items),
                "openings": order_page.openings(order, items),
                "purchase_groups": grouped_items(order.items.all()),
                "item_names": names,
                "place": (
                    numbers[job.line.item.pk]
                    if len(items) > 1 and job is not None and len(job.lines) == 1
                    else None
                ),
                "owed_rows": [
                    line
                    for line in view.lines
                    if line.state == "refund_owed" and rights.see_refunds
                ],
                "product_count": len(items),
                # What supply cost is for whoever delivers, and for the owner.
                "sees_cost": rights.act,
                "sees_account": sees_account,
                "rights": rights,
                "return_to": back,
                "here": panel_steps.order_url(
                    order.pk, back, item=job.line.item.pk if job is not None else None
                ),
                "order_href": panel_steps.order_url(order.pk, back),
                "list_url": back or reverse("admin:orders_order_changelist"),
                "list_label": (
                    gettext("بازگشت به فهرست سفارش‌ها")
                    if not back or _is_order_list(back)
                    else gettext("بازگشت به %(place)s") % {"place": place_name(back)}
                ),
                "next_order": self._next_order(request, order, back),
                "account_href": (
                    with_return_to(
                        reverse("admin:accounts_user_change", args=[order.user_id]),
                        page_address(request),
                    )
                    if sees_account
                    else ""
                ),
                "cancels_order": cancels_order,
                # A form's answer that carries another number means the order has moved on.
                "version": max(last_events.values(), default=0),
                **money_parts,
            },
            status=status,
        )
        # It can hold what was typed in a refused form, and the shop's own answers to requests.
        return _private(response)

    def can_pay(self, request: HttpRequest, order: Order) -> bool:
        """Whether a payment can be recorded on it by this account. The payments app answers."""
        return False

    def _money_parts(
        self,
        request: HttpRequest,
        order: Order,
        job: panel_steps.Job | None,
        *,
        can_pay: bool,
        typed: dict[str, Any],
    ) -> dict[str, Any]:
        """The payments app's share of the page: what was paid and paid back, and its forms."""
        return {}

    def _say_why_no_work(
        self, request: HttpRequest, lines: Sequence[panel_steps.Line], item_id: int | None
    ) -> None:
        line = next((line for line in lines if line.item.pk == item_id), None)
        if line is None:
            return
        if line.item.status == OrderItem.Status.DELIVERED:
            said = gettext("این محصول تحویل داده شده است.")
        else:
            said = gettext("این محصول در صف تحویل نیست. وضعیت: %(state)s") % {"state": line.label}
        self.message_user(request, said, messages.INFO)

    def _open_work(
        self,
        request: HttpRequest,
        order: Order,
        job: panel_steps.Job,
        rights: panel_steps.Rights,
        *,
        at: datetime,
        events: Sequence[OrderItemEvent],
        back: str,
        typed: dict[str, Any],
    ) -> dict[str, Any]:
        """The open work: what has to be read for it, and its forms, each only where the product's
        present state and this account's rights allow it."""
        item, kind = job.line.item, job.kind
        event_id = max((event.pk for event in events), default=None)
        work: dict[str, Any] = {"item": item, "line": job.line, "event_id": event_id, "forms": []}
        if kind in ("unpaid", "refund"):
            return work
        received = [
            event.created_at
            for event in events
            if (event.from_status, event.to_status)
            == (OrderItem.Status.AWAITING_INPUT, OrderItem.Status.QUEUED)
        ]
        # Any product can be asked about, one that needs no details by itself included.
        if item.product_snapshot.get("requires_customer_input") or received or kind == "waiting":
            work["input"] = {
                "label": panel_steps.input_word(item),
                "has_value": getattr(item, "has_input", False),
                # The last time they came; input_received_at keeps the first, for the clock.
                "at": received[-1] if received else item.input_received_at,
                "again": bool(received) and item.input_received_at not in (None, received[-1]),
                # Opens by itself for whoever is about to deliver with it.
                "opens": kind == "deliver" and rights.act and not job.stopped,
            }
        if kind == "replace":
            claims = [
                event
                for event in events
                if event.to_status == OrderItem.Status.REPLACEMENT_REQUESTED
            ]
            work["claim"] = claims[-1] if claims else None
            work["claim_title"] = order_page.claim_title(claims[-1]) if claims else ""
        if not rights.act:
            return work
        here = panel_steps.order_url(order.pk, back, item=item.pk)
        if rights.cancel:
            work["cancel_options"], work["cancel_refusal"] = self._cancel_options(item)
            if work["cancel_options"]:
                work["forms"].append("cancel")
                sums = {amount for _reason, _label, amount in work["cancel_options"]}
                work["cancel_amount"] = sums.pop() if len(sums) == 1 else None
        if job.stopped:
            return work
        if kind == "waiting":
            work["receive"] = "receive" if item.due_at is None else "resume"
            work["can_correct"] = work["receive"] == "resume" and can_correct_input(item)
            work["forms"].append(work["receive"])
            return work
        if kind == "deliver":
            work["ready_questions"] = panel_steps.ready_questions(item)
            work["forms"].append("request")
            if item.due_at is not None and not item.sla_paused_at:
                work["delay_choices"] = order_page.delay_choices(item, at)
                work["drawn_at"] = repr(at.timestamp())
                work["forms"].append("delay")
        else:
            work["forms"].append("reject")
            refused = (typed.get("refused") or {}).get("action")
            asked = request.GET.get("answer", "") if request.method == "GET" else ""
            work["answer"] = (
                "new"
                if typed.get("delivery_form") is not None
                else refused if refused in ("reject", "cancel") else asked
            )
        form = typed.get("delivery_form")
        if form is None:
            form = self._delivery_form(item, kind, event_id, None, order_page.last_titles(item))
        preview = typed.get("preview")
        lines = form.lines()
        filled = max(
            [2, *(n for n, line in enumerate(lines, 1) if any(box.value() for box in line))]
        )
        supplied = supply.supply_of_order(item.plan)
        sources: list[supply.Source] = []
        linked = 0
        owner = request.user.is_superuser
        # Suppliers are the owner's, the plan's own supplier address among them.
        if owner:
            sources, linked = supply.plan_sources(supplied, here)
        offers = f"{reverse('admin:catalog_product_supplier_offers')}?plan={item.plan_id}"
        plan = reverse("admin:catalog_product_supplier_watch_plan", args=[item.plan_id])
        work |= {
            "delivery": True,
            "form": form,
            "preview": preview,
            # The end the plan's length gives, when a first delivery was typed with another.
            "usual_end": (
                form.initial["expires_on"]
                if kind == "deliver"
                and preview
                and preview.expires_at != form.initial["expires_on"]
                else None
            ),
            # Every line that holds something stands open; the empty ones after it wait in a fold.
            "typed_lines": lines[:filled],
            "spare_lines": lines[filled:],
            "line_titles": _LINE_TITLES,
            "renewed_login": item.renews.deliveries.exists() if item.renews else False,
            "sources": sources,
            "more_sources": max(0, linked - len(sources)),
            "sources_href": with_return_to(plan, here),
            "supplier_url": item.plan.supplier_url if owner else "",
            "supplier_name": (
                (urlsplit(item.plan.supplier_url).hostname or "").removeprefix("www.")
                if owner
                else ""
            ),
            "delivery_template": supply.delivery_note(item.plan, supplied),
            "moved": supply.moved_since_ordered([item]) if kind == "deliver" else [],
            "offers_href": with_return_to(offers, here) if owner else "",
        }
        return work

    @staticmethod
    def _cancel_options(item: OrderItem) -> tuple[list[tuple[str, Any, Any]], str]:
        """The reasons this item's status allows today, each with what it would owe; the service
        reads the same refund_amount, so the page cannot promise another figure."""
        options: list[tuple[str, Any, Any]] = []
        refusal = ""
        for reason, statuses in PAID_CANCELLATIONS.items():
            if item.status not in statuses:
                continue
            try:
                amount = refund_amount(item, reason)
            except ValidationError as refused:
                refusal = refusal or " ".join(refused.messages)
            else:
                label = (
                    _("بازپرداخت پس از درخواست تعویض")
                    if reason == OrderItem.CancelReason.WARRANTY_REFUND
                    else OrderItem.CancelReason(reason).label
                )
                options.append((reason, label, amount))
        return options, refusal

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> Any:
        if not self.has_view_permission(request):
            raise PermissionDenied
        at = timezone.now()
        base = super().get_queryset(request)
        base, _duplicates = self.get_search_results(request, base, request.GET.get("q", ""))
        flags = {
            name: Exists(OrderItem.objects.filter(order_id=OuterRef("pk"), status=state))
            for name, state in _QUEUE_STATES.items()
        }
        # In the order the work is taken, as apps/orders/status.py ranks it.
        names = [("queued", _("تحویل")), ("claims", _("درخواست تعویض"))]
        if request.user.has_perm("payments.view_refund"):
            flags["refunds"] = _owes_refund()
            names.append(("refunds", _("بازپرداخت")))
        names += [
            ("waiting", _("اطلاعات")),
            ("unpaid", _("پرداخت")),
            ("renewals", _("تمدید")),
        ]
        flags["renewals"] = _has_renewal()
        late = Exists(
            OrderItem.objects.filter(
                order_id=OuterRef("pk"),
                status=OrderItem.Status.QUEUED,
                due_at__lte=at,
                sla_paused_at__isnull=True,
            )
        )
        counts = base.aggregate(
            late=Count("pk", filter=late),
            **{name: Count("pk", filter=flag) for name, flag in flags.items()},
        )
        late_count = counts.pop("late")
        tabs = []
        for name, label in (*names, ("all", _("همه"))):
            params = request.GET.copy()
            for key in ("p", "o", "all", _SEARCH_IN_TAB):
                params.pop(key, None)
            params["tab"] = name
            if (words := params.get("q", "").strip()) and name != "all":
                params[_SEARCH_IN_TAB] = words
            tabs.append(
                {
                    "name": name,
                    "label": label,
                    "url": "?" + params.urlencode(),
                    "count": counts.get(name),
                }
            )
        expiry = expiry_check(at)
        tab = queue_tab(request)
        # Loud only where unpaid orders are listed, and only while one is held or none will be
        # let go. Everywhere else a quiet line under the list says it.
        expiry_notice = (
            expiry.stale and tab in _UNPAID_TABS and (expiry.backlog > 0 or expiry.program_off)
        )
        context = {
            **(extra_context or {}),
            "title": self.opts.verbose_name_plural,
            "queue_counts": counts,
            "queue_tabs": tabs,
            "queue_tab": tab,
            "queue_late": late_count if tab in ("queued", "all") else 0,
            # A search or a column's own sorting replaces the tab's order.
            "queue_hint": "" if {"q", "o"} & set(request.GET) else _TAB_HINTS[tab],
            "queue_empty": _TAB_EMPTY[tab],
            # A customer's support identifier is in no column, so the search cannot find it.
            "support_code": (
                request.GET.get("q", "").strip()
                if _looks_like_identifier(request.GET.get("q", ""))
                else ""
            ),
            "queue_busy": [row for row in tabs if row["count"] and row["name"] != tab],
            "queue_as_of": at,
            "expiry_last": expiry.last_success_at,
            "expiry_backlog": expiry.backlog,
            "expiry_stale": expiry.stale,
            "expiry_notice": expiry_notice,
            "program_off": expiry.program_off,
            "start_url": workers.start_url(request.user) if expiry.program_off else "",
        }
        return super().changelist_view(request, extra_context=context)

    def get_changelist(self, request: HttpRequest, **kwargs: Any) -> type[PanelChangeList]:
        return OrderChangeList

    def get_changelist_instance(self, request: HttpRequest) -> Any:
        changelist = super().get_changelist_instance(request)
        # The search finds a customer only for whoever may open accounts (get_search_results).
        if not request.user.has_perm("accounts.view_user"):
            changelist.search_help_text = gettext("سفارش یا محصول")
        return changelist

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[Order], search_term: str
    ) -> tuple[QuerySet[Order], bool]:
        raw = (search_term or "").strip()[:120]
        if not raw:
            return queryset, False
        latin = to_latin_digits(raw)
        cond = Q(pk__in=[])

        if (number := _typed_order_number(raw)) is not None:
            cond |= Q(order_number=number)

        # Historical product and plan names from the purchase snapshot, using Exists
        # so an order with multiple matching items is never duplicated or double-counted.
        item_matches = (
            OrderItem.objects.filter(order_id=OuterRef("pk"))
            .annotate(
                _snap_name=KeyTextTransform("name", "product_snapshot"),
                _snap_plan=KeyTextTransform("plan_title", "product_snapshot"),
            )
            .filter(Q(_snap_name__icontains=raw) | Q(_snap_plan__icontains=raw))
        )
        cond |= Q(Exists(item_matches))

        if request.user.has_perm("accounts.view_user"):
            phone_term = phone_search_term(latin)
            if phone_term:
                cond |= Q(user__phone__icontains=phone_term)
            # A whole address names one customer. As a part it would find every address that
            # ends with it too: ali@… is inside vali@….
            whole = "@" in raw and User.objects.filter(email__iexact=raw).exists()
            match = "iexact" if whole else "icontains"
            cond |= Q(**{f"user__email__{match}": raw}) | Q(**{f"placement_email__{match}": raw})
            handle = raw.lstrip("@").strip()
            if handle:
                cond |= Q(user__telegram_username__icontains=handle)
            if latin.isascii() and latin.isdigit() and len(latin) <= 18:
                cond |= Q(user__telegram_id=int(latin))

        if request.user.has_perm("payments.view_payment"):
            pay_q = reference_search(raw)
            cond |= Q(Exists(Payment.objects.filter(order_id=OuterRef("pk")).filter(pay_q)))

        if request.user.has_perm("payments.view_refund"):
            refund_q = reference_search(raw)
            if latin.isascii() and latin.isdigit() and len(latin) == 4:
                refund_q |= Q(destination_last4=latin)
            cond |= Q(
                Exists(Refund.objects.filter(order_item__order_id=OuterRef("pk")).filter(refund_q))
            )

        return queryset.filter(cond), False

    def palette_search_result(
        self, request: HttpRequest, obj: Order, default_description: str
    ) -> PanelSearchResult:
        whose = (
            panel_name(obj.user)
            if request.user.has_perm("accounts.view_user")
            else panel_toman(obj.total_amount)
        )
        return PanelSearchResult(
            title=panel_join((f"#{to_panel_digits(obj.order_number)}", whose)),
            description=default_description,
            link=reverse("admin:orders_order_change", args=[obj.pk]),
            icon="receipt_long",
            is_private=True,
        )

    def panel_rights(self, request: HttpRequest) -> panel_steps.Rights:
        """What this account may finish on an order. The payments app adds its own two."""
        act = self.has_view_permission(request) and request.user.has_perms(
            ["orders.change_order", "orders.change_orderitem"]
        )
        return panel_steps.Rights(
            act=act,
            cancel=act and request.user.has_perm("payments.add_refund"),
            see_refunds=request.user.has_perm("payments.view_refund"),
        )

    def _sees_items(self, request: HttpRequest) -> bool:
        return request.user.has_perm("orders.view_orderitem") or request.user.has_perm(
            "orders.change_orderitem"
        )

    def _next_order(self, request: HttpRequest, obj: Order, back: str) -> dict[str, Any] | None:
        """The order after this one in the tab the operator is working through, so a queue is
        worked without returning to its list. An order just handled has left the tab, so the
        first one left is next."""
        # A tab is worked through; a search, or the customer this order was opened from, is not:
        # the next order may belong to someone else, so its way back is the queue it came from.
        asked = QueryDict(urlsplit(back).query)
        keeps = bool(back) and _is_order_list(back) and not asked.get("q")
        tab = _known_tab(request.user, asked.get("tab", "queued")) if keeps else "queued"
        orders = ModelAdmin.get_queryset(self, request)
        for name in dict.fromkeys((tab if tab != "all" else "queued", "queued")):
            found = list(_tab_orders(orders, name).values_list("pk", flat=True)[:_NEXT_LIMIT])
            place = found.index(obj.pk) + 1 if obj.pk in found else 0
            rest = [pk for pk in found[place:] + found[:place] if pk != obj.pk]
            if rest:
                # The product the tab is about, whatever else that order waits for.
                item = _tab_items(
                    _with_facts(OrderItem.objects.filter(order_id=rest[0])), name
                ).values_list("pk", flat=True)
                target = (
                    back
                    if keeps and name == tab
                    else f"{reverse('admin:orders_order_changelist')}?tab={name}"
                )
                return {
                    "label": _NEXT_ORDER[name],
                    "url": panel_steps.order_url(rest[0], target, item=item.first()),
                    "rest": len(rest),
                }
        return None

    def _ways(
        self, request: HttpRequest, order_id: int, item_id: int | None = None
    ) -> dict[str, Any]:
        """The way back of a page opened from an order: to it, at the product it was opened for,
        carrying the list the operator came from."""
        back = read_return_to(request)
        return {
            "return_to": back,
            "order_href": panel_steps.order_url(order_id, back, item=item_id),
        }

    def _to_order(
        self, request: HttpRequest, order_id: int, item_id: int | None = None, answer: str = ""
    ) -> HttpResponse:
        back = read_return_to(request)
        return redirect(panel_steps.order_url(order_id, back, item=item_id, answer=answer))

    def get_queryset(self, request: HttpRequest) -> QuerySet[Order]:
        queryset = super().get_queryset(request)
        items = _with_facts(
            OrderItem.objects.defer("customer_input", "renews__customer_input").select_related(
                "plan__product", "refund", "renews__order"
            )
        )
        whole = items.annotate(
            has_account=Exists(Delivery.objects.filter(order_item=OuterRef("pk"))),
            # Their length is asked of the database, so nothing is decrypted to answer.
            has_input=GreaterThan(Length(Cast("customer_input", TextField())), 0),
        )
        prefetches: list[Any] = [Prefetch("items", queryset=whole)]
        if request.resolver_match and request.resolver_match.url_name == "orders_order_changelist":
            tab = queue_tab(request)
            queryset = _tab_orders(queryset, tab)
            prefetches = [Prefetch("items", queryset=items)]
            if tab != "all":
                # A tab shows one kind of item, but the next step weighs all of them.
                every = _with_facts(
                    OrderItem.objects.defer("customer_input").select_related("refund")
                )
                prefetches = [
                    Prefetch("items", queryset=_tab_items(items, tab)),
                    Prefetch("items", queryset=every, to_attr="every_item"),
                ]
        return queryset.select_related("user").prefetch_related(*prefetches)

    def _order_view(self, obj: Order) -> panel_steps.View:
        # The state column and the action column of a row describe one moment.
        view = getattr(obj, "panel_view", None)
        if view is None:
            rights = getattr(obj, "panel_rights", panel_steps.Rights())
            view = panel_steps.order_view(obj, timezone.now(), sees_refunds=rights.see_refunds)
            obj.panel_view = view  # type: ignore[attr-defined]
        return cast(panel_steps.View, view)

    @admin.display(description=_("محصول و وضعیت"))
    def queue_work(self, obj: Order) -> str:
        return render_to_string("admin/orders/queue_items.html", {"view": self._order_view(obj)})

    @admin.display(description=_("کار بعدی"))
    def next_action(self, obj: Order) -> str:
        view = self._order_view(obj)
        rights = getattr(obj, "panel_rights", panel_steps.Rights())
        back = getattr(obj, "panel_back", "")
        # A tab lists one kind of work, and the button is about the products the row shows. Where
        # this account may not do that work, it may still do what the order needs first.
        actions = [
            panel_steps.row_action(step, obj.pk, rights, back)
            for step in (panel_steps.next_step(view.shown), view.step)
        ]
        action = next((action for action in actions if not action.quiet), actions[0])
        return format_html(
            '<a class="{}" href="{}">{}<span class="sr-only"> {} {}</span></a>',
            "order-row-view" if action.quiet else "order-input-action order-row-action",
            action.url,
            action.label,
            _("سفارش"),
            to_panel_digits(obj.order_number),
        )

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    @admin.display(description=_("شماره‌ی سفارش"), ordering="order_number")
    def number(self, obj: Order) -> str:
        return format_html(
            '<span class="order-number">{}</span>', to_panel_digits(obj.order_number)
        )

    @admin.display(description=_("مشتری"))
    def customer(self, obj: Order) -> str:
        return format_html(
            '<bdi class="order-customer{}" dir="ltr">{}</bdi>',
            " order-customer--number" if obj.user.phone else "",
            panel_name(obj.user),
        )

    @admin.display(description=_("مبلغ نهایی"), ordering="total_amount")
    def amount(self, obj: Order) -> str:
        return panel_toman(obj.total_amount)

    @admin.display(description=_("جمع محصولات"))
    def subtotal_amount(self, obj: Order) -> str:
        return panel_toman(obj.subtotal)

    @admin.display(description=_("تخفیف"))
    def discount(self, obj: Order) -> str:
        if not obj.discount_amount:
            return str(_("بدون تخفیف"))
        return f"{panel_toman(obj.discount_amount, with_unit=False)} {_('تومان')}"

    @admin.display(description=_("وضعیت محصولات"))
    def item_states(self, obj: Order) -> str:
        # The list's own words: a late product is «دیر شده» there, so it is here too.
        lines = self._order_view(obj).shown
        states = dict.fromkeys((line.tone, line.item.status, line.label) for line in lines)
        return format_html_join(
            " ", '<span class="order-status" data-tone="{}" data-state="{}">{}</span>', states
        )

    @admin.display(description=_("زمان ثبت"), ordering="created_at")
    def placed(self, obj: Order) -> str:
        return panel_moment(obj.created_at)


_SUPPORT_HINT_RE = re.compile(r"^[23456789A-HJ-NP-Za-hj-np-z\s-]{8,20}$")
PALETTE_OFFER_LIMIT = 3
_SUPPORT_WORDS = ("پشتیبانی", "شناسه", "support", "token", "کد پشتیبانی")


def _looks_like_identifier(words: str) -> bool:
    """Whether what was typed may be a customer's support identifier. A whole one is known by its
    form: one in 36 happens to have no digit at all."""
    raw = words.strip()[:120]
    compact = re.sub(r"[\s-]+", "", raw)
    return bool(support_tokens(raw)) or (
        len(compact) >= 8
        and bool(_SUPPORT_HINT_RE.fullmatch(raw))
        and any(ch.isalpha() for ch in compact)
        and any(ch.isdigit() for ch in compact)
    )


def palette_search_extras(request: HttpRequest, term: str) -> list[PanelSearchResult]:
    """Permission-checked palette shortcuts: POST support lookup, the panel's jobs, some of which
    no menu item opens, unmatched money by its bank reference, and owner-only supplier offers.

    The support lookup leads when it is asked for by name. A term that only looks like an
    identifier (they mix digits and letters) gets it below what was found, so a product's name
    never sits under it. A few offers, those named so before those whose supplier is, and one
    link to all of them: the shop's own products are what a search in the panel is for.
    """
    from urllib.parse import urlencode

    from apps.catalog.dashboard import panel_jobs  # it reads this module's queue

    raw = (term or "").strip()[:120]
    if not raw:
        return []
    lowered = raw.lower()
    results: list[PanelSearchResult] = []

    if request.user.has_perm("orders.view_order") or request.user.has_perm("orders.change_order"):
        by_name = any(word in lowered for word in _SUPPORT_WORDS)
        if by_name or _looks_like_identifier(raw):
            results.append(
                PanelSearchResult(
                    title=str(_("جستجو با شناسه‌ی پشتیبانی")),
                    description=str(_("پیدا کردن سفارش از روی شناسه‌ای که مشتری فرستاده است")),
                    link=reverse("admin:orders_order_support_lookup"),
                    icon="person_search",
                    is_private=False,
                    leads=by_name,
                )
            )

    jobs = panel_jobs(request)
    results.extend(
        PanelSearchResult(
            title=str(job["label"]),
            description=str(_("کارهای پنل")),
            link=job["url"],
            icon="task_alt",
            is_page=True,
        )
        for job in jobs
        if names(raw, job["label"])
    )
    if any(job["key"] == "unmatched" for job in jobs):
        results.extend(
            PanelSearchResult(
                title=panel_join((row.bank_ref, panel_toman(row.amount))),
                description=str(_("پول‌های بلاتکلیف")),
                link=reverse("admin:orders_order_close_unmatched", args=[row.pk]),
                icon="payments",
                is_private=True,
            )
            for row in listed_with(raw)
        )

    if request.user.is_active and request.user.is_superuser:
        offers = (
            SupplierItem.objects.filter(is_active=True)
            .filter(
                Q(name__icontains=raw)
                | Q(product_id__icontains=raw)
                | Q(supplier__display_name__icontains=raw)
                | Q(supplier__handle__icontains=raw)
            )
            .annotate(
                is_named_so=Case(
                    When(Q(name__icontains=raw) | Q(product_id__icontains=raw), then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .select_related("supplier")
            # The last raw answer and the logo are the heaviest columns, and no row shows them.
            .defer("supplier__items", "supplier__avatar_data")
            .order_by("is_named_so", "usd_equivalent_price", "pk")[:PALETTE_OFFER_LIMIT]
        )
        offers_base = reverse("admin:catalog_product_supplier_offers")
        desc_prefix = str(_("پیشنهاد تأمین‌کننده"))
        for item in offers:
            query = urlencode({"q": item.product_id or item.name[:60]})
            results.append(
                PanelSearchResult(
                    title=item.name[:90],
                    # Isolated: a Latin name that ends in a mark lost it to the other side.
                    description=panel_join((desc_prefix, f"\u2068{item.supplier.label}\u2069")),
                    link=f"{offers_base}?{query}",
                    icon="storefront",
                    is_private=False,
                )
            )
        if offers:
            results.append(
                PanelSearchResult(
                    title=str(_("همه‌ی پیشنهادها برای «%(term)s»") % {"term": raw}),
                    description=desc_prefix,
                    link=f"{offers_base}?{urlencode({'q': raw})}",
                    icon="storefront",
                    is_private=False,
                )
            )

    return results
