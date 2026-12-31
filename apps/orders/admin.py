"""Read-only purchase records in the existing operator panel."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, cast
from urllib.parse import urlsplit

from django import forms
from django.contrib import admin, messages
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
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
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
from django.utils.translation import gettext, ngettext, pgettext_lazy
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
from apps.orders import holiday, panel_steps, supply
from apps.orders import report as order_report
from apps.orders import status as order_status
from apps.orders.access_log_admin import AccessLogAdmin
from apps.orders.discount_admin import DiscountAdmin
from apps.orders.models import (
    ClaimDetail,
    CredentialAccessLog,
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
    MAX_DELAY_HOURS,
    PAID_CANCELLATIONS,
    DeliveryContent,
    DeliveryLine,
    cancel_paid_item,
    cancel_unpaid_order,
    delay_supply,
    deliver_item,
    delivery_content,
    find_support_order,
    input_escalation_cutoff,
    match_support_token,
    open_claim,
    operator_claim_reasons,
    parse_support_token,
    receive_input,
    refund_amount,
    reject_claim,
    replace_delivery,
    request_input,
    resume_input,
    reveal_claim_detail,
    reveal_customer_input,
    reveal_delivery,
    unpaid_cancellation_refusal,
)
from apps.orders.work import expiry_check, order_jobs, stopped_jobs, unmatched_job
from apps.payments.models import Payment, Refund, UnmatchedMoney
from apps.payments.selectors import listed_with, reference_search

admin.site.register(Review, ReviewAdmin)
admin.site.register(DiscountCode, DiscountAdmin)
admin.site.register(CredentialAccessLog, AccessLogAdmin)

# Which product and plan an item row is about, read from the purchase record in
# the same query. An annotation, so no OrderItem is built and the encrypted
# input is never selected.
_ITEM_NAME = KeyTextTransform("name", "order_item__product_snapshot")
_ITEM_PLAN = KeyTextTransform("plan_title", "order_item__product_snapshot")

_QUEUE_STATES = {
    "unpaid": OrderItem.Status.PENDING_PAYMENT,
    "queued": OrderItem.Status.QUEUED,
    "waiting": OrderItem.Status.AWAITING_INPUT,
    "claims": OrderItem.Status.REPLACEMENT_REQUESTED,
}
# What each tab's oldest work is measured by.
_QUEUE_ORDER = {"queued": "due_at", "waiting": "input_requested_at", "claims": "delivered_at"}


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
        ("unpaid", _("منتظر پرداخت"), "attention", f"{queue}?tab=unpaid"),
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
    "claims": _("قدیمی‌ترین تحویل بالای فهرست است."),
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
    "unpaid": _("هیچ سفارشی منتظر پرداخت نیست"),
    "renewals": _("تمدیدی در انتظار تحویل نیست"),
    "all": _("هنوز سفارشی ثبت نشده است"),
}
# The link to the next order of the list the operator is working through.
_NEXT_ORDER = {
    "queued": _("سفارش بعدی در صف تحویل"),
    "claims": _("درخواست تعویض بعدی"),
    "refunds": _("بازپرداخت بعدی"),
    "waiting": _("سفارش بعدی منتظر اطلاعات"),
    "unpaid": _("سفارش بعدی منتظر پرداخت"),
    "renewals": _("تمدید بعدی"),
}
# The lists that hold unpaid orders, where it matters that nothing cancels them.
_UNPAID_TABS = frozenset({"unpaid", "all"})
# How far «سفارش بعدی» looks: a queue longer than this is worked from its list.
_NEXT_LIMIT = 200


def _is_order_list(address: str) -> bool:
    return urlsplit(address).path == reverse("admin:orders_order_changelist")


def _claimed_at() -> Subquery:
    """When the open claim was made: how long a customer has waited for a replacement."""
    return Subquery(
        OrderItemEvent.objects.filter(
            order_item=OuterRef("pk"), to_status=OrderItem.Status.REPLACEMENT_REQUESTED
        )
        .order_by("-pk")
        .values("created_at")[:1]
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
    return queryset.annotate(
        queue_first=Min(f"items__{_QUEUE_ORDER[tab]}", filter=Q(items__status=state))
    ).order_by(F("queue_first").asc(nulls_last=True), "pk")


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


def _open_claim(item: OrderItem) -> OrderItemEvent | None:
    """The replacement request this product waits on, with its reason and note."""
    return (
        item.events.filter(to_status=OrderItem.Status.REPLACEMENT_REQUESTED).order_by("-pk").first()
    )


# Each form asks for its note under a name of its own, so its refusal uses that name.
_NOTE_MISSING = {
    "claim": _("یادداشت را بنویسید."),
    "reject": _("دلیل رد درخواست را بنویسید."),
    "delay": _("دلیل تأخیر را بنویسید."),
    "cancel": _("توضیح لغو را بنویسید."),
}


def _unfilled(action: str, typed: dict[str, str]) -> dict[str, Any]:
    """What is missing or wrong in the form of an item's action, by box, in the order they
    stand. The services refuse the same, one thing at a time."""
    wrong: dict[str, Any] = {}
    if action == "claim" and not typed["reason"]:
        wrong["reason"] = _("یکی از دلیل‌ها را انتخاب کنید.")
    hours = to_latin_digits(typed["hours"]).strip()
    if action == "delay" and not (
        re.fullmatch(r"[0-9]{1,3}", hours) and 1 <= int(hours) <= MAX_DELAY_HOURS
    ):
        wrong["hours"] = _("تأخیر را به ساعت بنویسید، از ۱ تا ۷۲.")
    if not typed["note"].strip():
        wrong["note"] = _NOTE_MISSING[action]
    return wrong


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
                self.add_error(missing[0], _("در هر سطر، عنوان و مقدار را وارد کنید."))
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
    list_display = ("number", "customer", "queue_work", "amount", "placed", "next_action")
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
            token = parse_support_token(request.POST.get("support_token", ""))
            if token is None:
                outcome = "invalid"
            else:
                try:
                    order = find_support_order(
                        actor=cast(User, request.user),
                        token=token,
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
        try:
            matched = match_support_token(
                order_id=order.pk,
                actor=cast(User, request.user),
                support_token=request.POST.get("support_token", ""),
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
            },
            status=503 if matched is None else 200,
        )
        response["Referrer-Policy"] = "same-origin"
        response["X-Robots-Tag"] = "noindex, nofollow"
        return response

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
        try:
            try:
                expected = int(request.POST.get("expected_event_id", ""))
            except ValueError:
                raise ValidationError(
                    _("وضعیت محصول عوض شده است. صفحه را دوباره باز کنید.")
                ) from None
            service(
                order_id=order_id,
                item_id=item_id,
                actor=cast(User, request.user),
                expected_event_id=expected,
            )
        except ValidationError as error:
            return render(
                request,
                "admin/orders/input_action_error.html",
                {
                    **self.admin_site.each_context(request),
                    **self._ways(request, order.pk),
                    "opts": self.opts,
                    "order": order,
                    "title": _("اطلاعات فعال‌سازی"),
                    "error": " ".join(error.messages),
                },
                status=400,
            )
        self.message_user(
            request,
            (
                _("درخواست اطلاعات ثبت شد. وقتی اطلاعات برسد، مهلت تحویل ادامه پیدا می‌کند.")
                if action == "request"
                else _("دریافت اطلاعات ثبت شد. محصول در صف تحویل است.")
            ),
            messages.SUCCESS,
        )
        return self._to_order(request, order_id)

    # A claim note may quote an account detail; keep it out of error reports.
    @method_decorator(sensitive_post_parameters("note"))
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
            return self._to_order(request, order_id)
        if request.method != "POST":
            return HttpResponseNotAllowed(["GET", "POST"])
        actions: dict[str, tuple[Callable[..., OrderItem], Any]] = {
            "claim": (open_claim, _("درخواست تعویض ثبت شد.")),
            "reject": (reject_claim, _("درخواست تعویض رد شد.")),
            "delay": (delay_supply, _("تأخیر ثبت شد و مهلت تحویل عقب رفت.")),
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
        item = self._delivery_item(order_id, item_id)
        changes: dict[str, Any] = {}
        typed = {name: request.POST.get(name, "") for name in ("hours", "reason", "note")}
        wrong = _unfilled(action, typed)
        # The box the refused form opens at: the first wrong one, else its first.
        focus = next(iter(wrong), {"claim": "reason", "delay": "hours"}.get(action, "note"))
        try:
            if wrong:
                raise ValidationError(list(wrong.values()))
            try:
                expected = int(request.POST.get("expected_event_id", ""))
            except ValueError:
                raise ValidationError(
                    _("وضعیت محصول عوض شده است. صفحه را دوباره باز کنید.")
                ) from None
            if action == "delay":
                changes["hours"] = int(to_latin_digits(typed["hours"]))
            if action in ("claim", "cancel"):
                changes["reason"] = typed["reason"]
            service(
                order_id=order_id,
                item_id=item_id,
                actor=cast(User, request.user),
                expected_event_id=expected,
                note=typed["note"],
                **changes,
            )
        except ValidationError as error:
            # The same page with this form open and what was typed still in it.
            item = self._delivery_item(order_id, item_id)
            mode, event_id = self._delivery_mode(item), self._last_event(item)
            return self._delivery_page(
                request,
                order,
                item,
                mode,
                event_id,
                self._delivery_form(item, mode, event_id, None),
                refused={
                    "action": action,
                    "message": " ".join(error.messages),
                    "focus": focus,
                    "wrong": wrong,
                    **typed,
                },
            )
        self.message_user(request, done, messages.SUCCESS)
        if typed["reason"] == OrderItem.CancelReason.SUPPLY_FAILURE:
            self._say_it_is_still_sold(request, item.plan_id)
        if action in ("reject", "cancel"):
            return self._to_order(request, order_id)
        return redirect(panel_steps.deliver_url(item, read_return_to(request)))

    @method_decorator(sensitive_post_parameters("note"))
    def cancel_unpaid_view(self, request: HttpRequest, order_id: int) -> HttpResponse:
        if not self.panel_rights(request).act:
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        return self._reason_page(
            request,
            order,
            lambda note: cancel_unpaid_order(
                order_id=order.pk, actor=cast(User, request.user), note=note
            ),
            title=_("لغو سفارش"),
            text=_("اگر مشتری پول را خارج از درگاه فرستاده است، لغو نکنید و پرداخت را ثبت کنید."),
            closed=unpaid_cancellation_refusal(order.items.all()),
            facts=[
                (_("جمع نهایی سفارش"), panel_toman(order.total_amount)),
                (_("مهلت پرداخت"), panel_moment(order.unpaid_expires_at)),
            ],
            label=_("دلیل لغو"),
            missing=_("دلیل لغو را بنویسید."),
            effects=_(
                "لغو برگشت ندارد و دیگر نمی‌توانید برای این سفارش پرداخت ثبت کنید. اگر بعداً پولی"
                " برایش رسید، آن را در پول‌های بلاتکلیف ثبت کنید. اگر ایمیل یا تلگرام مشتری را داشته"
                " باشیم، به او خبر می‌دهیم."
            ),
            done=_("سفارش لغو شد."),
        )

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
            context = {
                "detail": reveal_claim_detail(
                    order_id=order_id, item_id=item_id, actor=actor, ip=ip
                )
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
                    **self._ways(request, order_id, item if target != "delivery" else None),
                    **context,
                    "title": title,
                    "order": order,
                    "item": item,
                    "item_number": item_numbers([order.pk])[item.pk],
                    "opts": self.opts,
                },
            )
        )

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
        item = self._delivery_item(order_id, item_id)
        event_id = self._last_event(item)
        mode = self._delivery_mode(item)
        form = self._delivery_form(
            item, mode, event_id, request.POST if request.method == "POST" else None
        )
        step, preview, error = request.POST.get("step", ""), None, ""
        can_deliver = mode in ("deliver", "replace")
        if request.method == "POST" and form.is_valid():
            content = form.cleaned_data["content"]
            if step == "preview" and not can_deliver:
                error = str(_("الان نمی‌توانید برای این محصول اطلاعات تحویل ثبت کنید."))
            elif step == "preview" and form.cleaned_data["expected_event_id"] != event_id:
                # A preview of a page the item has moved past would only be refused at confirm.
                error = str(_("وضعیت محصول عوض شده است. صفحه را دوباره باز کنید."))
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
                    error = " ".join(failure.messages)
                else:
                    self.message_user(
                        request,
                        _("تعویض ثبت شد.") if mode == "replace" else _("تحویل ثبت شد."),
                        messages.SUCCESS,
                    )
                    return self._to_order(request, order_id)
        return self._delivery_page(
            request, order, item, mode, event_id, form, preview=preview, error=error
        )

    @staticmethod
    def _delivery_item(order_id: int, item_id: int) -> OrderItem:
        return get_object_or_404(
            OrderItem.objects.defer("customer_input", "renews__customer_input").select_related(
                "plan__product", "renews__order"
            ),
            pk=item_id,
            order_id=order_id,
        )

    @staticmethod
    def _last_event(item: OrderItem) -> int | None:
        return item.events.order_by("-pk").values_list("pk", flat=True).first()

    @staticmethod
    def _delivery_mode(item: OrderItem) -> str | None:
        # deliver (A5), claim (A9) and replace (A10a) are separate services; the page
        # only chooses which one this item's status allows.
        # The rule deliver_item keeps: a stopped clock is a holiday's, and may still be delivered.
        return {
            OrderItem.Status.QUEUED: "deliver" if holiday.clock_allows_delivery(item) else None,
            OrderItem.Status.DELIVERED: "claim",
            OrderItem.Status.REPLACEMENT_REQUESTED: "replace",
        }.get(cast(OrderItem.Status, item.status))

    @staticmethod
    def _delivery_form(
        item: OrderItem, mode: str | None, event_id: int | None, data: QueryDict | None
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
            },
            warranty=item.product_snapshot.get("warranty"),
            replacement=mode == "replace",
        )

    def _delivery_page(
        self,
        request: HttpRequest,
        order: Order,
        item: OrderItem,
        mode: str | None,
        event_id: int | None,
        form: DeliveryForm,
        *,
        preview: DeliveryContent | None = None,
        error: str = "",
        refused: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """The delivery page in every state: its form, its preview, or one of its other
        actions refused, with that action's form open again."""
        can_deliver = mode in ("deliver", "replace")
        back = read_return_to(request)
        # Not this request's own address: a refused action was sent to another one.
        here = panel_steps.deliver_url(item, with_return_to(back, "") if back else "")
        claim_event = _open_claim(item) if mode == "replace" else None
        # The reasons this item's status allows today, each with what it would owe; the
        # service reads the same refund_amount, so the page cannot promise another figure.
        cancel_options: list[tuple[str, Any, Any]] = []
        cancel_refusal = ""
        if request.user.has_perm("payments.add_refund"):
            for reason, statuses in PAID_CANCELLATIONS.items():
                if item.status not in statuses:
                    continue
                try:
                    amount = refund_amount(item, reason)
                except ValidationError as refusal:
                    cancel_refusal = cancel_refusal or " ".join(refusal.messages)
                else:
                    label = (
                        _("بازپرداخت پس از درخواست تعویض")
                        if reason == OrderItem.CancelReason.WARRANTY_REFUND
                        else OrderItem.CancelReason(reason).label
                    )
                    cancel_options.append((reason, label, amount))
        # Each action's form stands only where the item's present state allows it. A page the item
        # has moved past says at its top why nothing was recorded.
        has_form = {
            "claim": mode == "claim",
            "reject": mode == "replace",
            "delay": mode == "deliver" and not item.sla_paused_at,
            "cancel": bool(cancel_options),
        }
        if refused and not has_form[refused["action"]]:
            error, refused = refused["message"], None
        sources: list[supply.Source] = []
        linked = 0
        supplier_url = ""
        # Suppliers are the owner's, the plan's own supplier address among them.
        supplied = supply.supply_of_order(item.plan)
        if request.user.is_superuser:
            sources, linked = supply.plan_sources(supplied, here)
            supplier_url = item.plan.supplier_url
        delivery_template = supply.delivery_note(item.plan, supplied)
        bank_ref = None
        if request.user.has_perm("payments.view_payment"):
            bank_ref = (
                order.payments.filter(status="verified").values_list("bank_ref", flat=True).first()
            )
        response = render(
            request,
            "admin/orders/delivery.html",
            {
                **self.admin_site.each_context(request),
                **self._ways(request, order.pk),
                "opts": self.opts,
                "title": {
                    "claim": _("درخواست تعویض"),
                    "replace": _("رسیدگی به تعویض"),
                    # The same words name the message a customer gets once it is delivered.
                }.get(mode or "", pgettext_lazy("page title", "تحویل محصول")),
                "order": order,
                "item": item,
                "item_number": item_numbers([order.pk])[item.pk],
                "form": form,
                "preview": preview,
                # The end the plan's length gives, when a first delivery was typed with another.
                "usual_end": (
                    form.initial["expires_on"]
                    if mode == "deliver"
                    and preview
                    and preview.expires_at != form.initial["expires_on"]
                    else None
                ),
                "error": error,
                "event_id": event_id,
                "bank_ref": bank_ref,
                "can_deliver": can_deliver,
                "mode": mode,
                "renewed_login": item.renews.deliveries.exists() if item.renews else False,
                "line": panel_steps.item_line(
                    item,
                    order.unpaid_expires_at,
                    timezone.now(),
                    sees_refunds=request.user.has_perm("payments.view_refund"),
                ),
                "here": here,
                # By the form it is about, so each form reads its own.
                "refused": {refused["action"]: refused} if refused else {},
                "sources": sources,
                "more_sources": max(0, linked - len(sources)),
                "sources_href": with_return_to(
                    reverse("admin:catalog_product_supplier_watch_plan", args=[item.plan_id]), here
                ),
                "supplier_url": supplier_url,
                "delivery_template": delivery_template,
                "moved": supply.moved_since_ordered([item]) if mode == "deliver" else [],
                "has_supply": bool(can_deliver or sources or supplier_url or delivery_template),
                "offers_href": (
                    with_return_to(
                        f"{reverse('admin:catalog_product_supplier_offers')}?plan={item.plan_id}",
                        here,
                    )
                    if request.user.is_superuser
                    else ""
                ),
                "line_titles": _LINE_TITLES,
                "more_lines_open": any(
                    title.value() or value.value() for title, value in form.lines()[2:]
                ),
                "claim_choices": (
                    [
                        (reason, OrderItemEvent.ClaimReason(reason).label)
                        for reason in operator_claim_reasons(item)
                    ]
                    if mode == "claim"
                    else []
                ),
                "claim": claim_event,
                # Whether words exist, asked without reading them: only the logged reveal reads.
                "claim_has_detail": bool(
                    claim_event
                    and ClaimDetail.objects.filter(event=claim_event, text__isnull=False).exists()
                ),
                "claim_telegram": (
                    ClaimDetail.objects.filter(event=claim_event)
                    .values_list("telegram", flat=True)
                    .first()
                    if claim_event
                    else ""
                ),
                "cancel_options": cancel_options,
                "cancel_refusal": cancel_refusal,
            },
            status=400 if error or refused or form.errors else 200,
        )
        return _private(response)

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
        names = [("queued", _("در صف تحویل")), ("claims", _("درخواست تعویض"))]
        if request.user.has_perm("payments.view_refund"):
            flags["refunds"] = _owes_refund()
            names.append(("refunds", _("بازپرداخت در انتظار واریز")))
        names += [
            ("waiting", _("منتظر اطلاعات مشتری")),
            ("unpaid", _("منتظر پرداخت")),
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
        for name, label in (*names, ("all", _("همه‌ی سفارش‌ها"))):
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

    def render_change_form(
        self,
        request: HttpRequest,
        context: dict[str, Any],
        add: bool = False,
        change: bool = False,
        form_url: str = "",
        obj: Order | None = None,
    ) -> Any:
        if obj:
            numbers = item_numbers([obj.pk])
            context.update(
                self._order_page(request, obj, numbers, can_pay=context.get("can_record_payment")),
                purchase_groups=grouped_items(obj.items.all()),
                order_timeline=self.history(obj),
                item_numbers=numbers,
                input_access_log=CredentialAccessLog.objects.filter(order_item__order_id=obj.pk)
                .select_related("user")
                .annotate(item_name=_ITEM_NAME, item_plan=_ITEM_PLAN),
            )
        return super().render_change_form(request, context, add, change, form_url, obj)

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

    def _order_page(
        self, request: HttpRequest, obj: Order, numbers: dict[int, int], *, can_pay: bool | None
    ) -> dict[str, Any]:
        """The order from top to bottom: the next step, each product, the ways onward."""
        back = read_return_to(request)
        rights = self.panel_rights(request)
        view = panel_steps.order_view(obj, timezone.now(), sees_refunds=rights.see_refunds)
        event_ids = (
            dict(
                OrderItemEvent.objects.filter(order_item__order=obj)
                .values("order_item_id")
                .annotate(event_id=Max("pk"))
                .values_list("order_item_id", "event_id")
            )
            if rights.act
            else {}
        )
        holiday_open = holiday.current() is not None
        sees_account = request.user.has_perm("accounts.view_user")
        sees_items = self._sees_items(request)
        sections = (
            panel_steps.item_sections(
                view.lines,
                view.step,
                rights,
                back,
                numbers=numbers,
                holiday_open=holiday_open,
                event_ids=event_ids,
            )
            if sees_items
            else []
        )
        # A refund is owed while another product comes first: its own control stays with it.
        owed = any(line.state == "refund_owed" for line in view.lines)
        owed_first = view.step is not None and view.step.state == "refund_owed"
        return {
            "panel": panel_steps.step_panel(
                view.step,
                view.lines,
                obj.pk,
                rights,
                back,
                can_pay=bool(can_pay),
                holiday_open=holiday_open,
                event_ids=event_ids,
                telegram=(obj.user.telegram_username or "") if sees_account else "",
                money=(
                    list(obj.unmatched_money.filter(status=UnmatchedMoney.Status.OPEN))
                    if view.step is None
                    else []
                ),
            ),
            "sections": sections,
            "moved": (
                supply.moved_since_ordered(
                    line.item for line in view.lines if line.state == "unpaid"
                )
                if rights.act
                else []
            ),
            # What the customer wrote stands with the step that answers it.
            "claim": (
                _open_claim(view.step.line.item)
                if view.step is not None and view.step.state == "replacement"
                else None
            ),
            # Without the right to see products, still which ones there are and where each stands,
            # as the list says to the same account. No price, no reveal and no control.
            "plain_lines": [] if sees_items else view.lines,
            # What supply cost is for whoever delivers, and for the owner.
            "sees_cost": rights.act,
            "owed_action": (
                panel_steps.refund_action(obj.pk, back)
                if owed and not owed_first and rights.execute_refunds
                else None
            ),
            "refund_rows": (
                [row for row in sections if row.line.state == "refund_owed"]
                if rights.see_refunds
                else []
            ),
            "return_to": back,
            "list_url": back or reverse("admin:orders_order_changelist"),
            "list_label": (
                gettext("بازگشت به فهرست سفارش‌ها")
                if not back or _is_order_list(back)
                else gettext("بازگشت به %(place)s") % {"place": place_name(back)}
            ),
            "next_order": self._next_order(request, obj, back),
            "account_href": (
                with_return_to(
                    reverse("admin:accounts_user_change", args=[obj.user_id]),
                    page_address(request),
                )
                if sees_account
                else ""
            ),
        }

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
                target = (
                    back
                    if keeps and name == tab
                    else f"{reverse('admin:orders_order_changelist')}?tab={name}"
                )
                return {
                    "label": _NEXT_ORDER[name],
                    "url": panel_steps.order_url(rest[0], target),
                    "rest": len(rest),
                }
        return None

    def _ways(
        self, request: HttpRequest, order_id: int, item: OrderItem | None = None
    ) -> dict[str, Any]:
        """The links of a page opened from an order: back to it, or on to the item's delivery,
        each carrying the list the operator came from."""
        back = read_return_to(request)
        delivers = (
            item is not None
            and item.status in (OrderItem.Status.QUEUED, OrderItem.Status.REPLACEMENT_REQUESTED)
            and self.panel_rights(request).act
        )
        return {
            "return_to": back,
            "order_href": panel_steps.order_url(order_id, back),
            "deliver_href": panel_steps.deliver_url(item, back) if item and delivers else "",
        }

    def _to_order(self, request: HttpRequest, order_id: int) -> HttpResponse:
        return redirect(panel_steps.order_url(order_id, read_return_to(request)))

    def get_queryset(self, request: HttpRequest) -> QuerySet[Order]:
        queryset = super().get_queryset(request)
        items = (
            OrderItem.objects.defer("customer_input", "renews__customer_input")
            .select_related("plan__product", "refund", "renews__order")
            .annotate(claimed_at=_claimed_at())
        )
        prefetches: list[Any] = [Prefetch("items", queryset=items)]
        if request.resolver_match and request.resolver_match.url_name == "orders_order_changelist":
            tab = queue_tab(request)
            queryset = _tab_orders(queryset, tab)
            if tab != "all":
                # A tab shows one kind of item, but the next step weighs all of them.
                every = (
                    OrderItem.objects.defer("customer_input")
                    .select_related("refund")
                    .annotate(claimed_at=_claimed_at())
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

    @admin.display(description=_("جمع نهایی"), ordering="total_amount")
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

    @admin.display(description=_("تاریخچه‌ی سفارش"))
    def history(self, obj: Order) -> str:
        numbers = item_numbers([obj.pk])
        events = (
            OrderItemEvent.objects.filter(order_item__order=obj)
            .annotate(item_name=_ITEM_NAME, item_plan=_ITEM_PLAN)
            .order_by("created_at", "pk")
        )
        # The mark of the panel's language, as in the templates.
        between = f"{_('،')} "
        rows = format_html_join(
            "",
            '<li><div class="order-timeline__head">{}<span>{}</span></div>'
            '<p class="order-timeline__meta">{}</p>'
            '<p class="order-timeline__note">{}</p></li>',
            (
                (
                    format_html(
                        '<span class="order-status" data-tone="{}" data-state="{}">{}</span>',
                        order_status.STATES[order_status.tracking_state(event.to_status)][1],
                        event.to_status,
                        event.get_to_status_display(),
                    ),
                    panel_moment(event.created_at),
                    format_html_join(
                        between,
                        "{}",
                        (
                            (format_html("<bdi>{}</bdi>", event.item_name or ""),),
                            (format_html("<bdi>{}</bdi>", event.item_plan or ""),),
                            (
                                _("محصول %(number)s")
                                % {"number": to_panel_digits(numbers[event.order_item_id])},
                            ),
                            (event.get_actor_display(),),
                            (
                                (
                                    _("وضعیت قبلی: %(state)s")
                                    % {"state": event.get_from_status_display()}
                                    if event.from_status
                                    else _("ثبت سفارش")
                                ),
                            ),
                        ),
                    ),
                    # Each in its own direction: a note is Persian in an English panel too.
                    format_html_join(
                        " · ",
                        "<bdi>{}</bdi>",
                        (
                            (words,)
                            for words in (
                                event.get_claim_reason_display(),
                                _correction_words(event),
                                event.note,
                            )
                            if words
                        ),
                    ),
                )
                for event in events
            ),
        )
        if not rows:
            return str(_("برای این سفارش هنوز چیزی ثبت نشده است."))
        return format_html('<ol class="order-timeline">{}</ol>', rows)


def _correction_words(event: OrderItemEvent) -> str:
    """What turned an order back: its two statuses alone do not say it."""
    if event.from_status and event.to_status == OrderItem.Status.PENDING_PAYMENT:
        return gettext("ثبت پرداخت لغو شد")
    if (event.from_status, event.to_status) == (
        OrderItem.Status.REFUNDED,
        OrderItem.Status.CANCELLED,
    ):
        return gettext("بانک پول را به حساب فروشگاه برگرداند")
    return ""


_SUPPORT_HINT_RE = re.compile(r"^[23456789A-HJ-NP-Za-hj-np-z\s-]{8,20}$")
PALETTE_OFFER_LIMIT = 3
_SUPPORT_WORDS = ("پشتیبانی", "شناسه", "support", "token", "کد پشتیبانی")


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
        compact = re.sub(r"[\s-]+", "", raw)
        by_name = any(word in lowered for word in _SUPPORT_WORDS)
        # A whole identifier is known by its form: one in 36 happens to have no digit at all.
        looks_like_one = parse_support_token(raw) is not None or (
            len(compact) >= 8
            and bool(_SUPPORT_HINT_RE.fullmatch(raw))
            and any(ch.isalpha() for ch in compact)
            and any(ch.isdigit() for ch in compact)
        )
        if by_name or looks_like_one:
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
