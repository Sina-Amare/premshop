"""Read-only purchase records in the existing operator panel."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import jdatetime
from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db.models import Case, Count, Exists, F, Max, Min, OuterRef, Prefetch, Q, QuerySet, When
from django.db.models.fields.json import KeyTextTransform
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import path, reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from django.views.decorators.debug import sensitive_post_parameters
from unfold.admin import ModelAdmin, TabularInline
from unfold.views import ChangeList

from apps.accounts.models import User
from apps.accounts.validators import phone_search_term
from apps.catalog.models import Product, SupplierItem
from apps.core.admin_site import PALETTE_MODEL_LIMIT, PanelSearchResult
from apps.core.formatting import (
    format_countdown,
    panel_jalali,
    panel_moment,
    panel_toman,
    to_latin_digits,
    to_panel_digits,
)
from apps.core.ratelimit import client_ip
from apps.orders import holiday
from apps.orders import report as order_report
from apps.orders import status as order_status
from apps.orders.models import (
    ClaimDetail,
    CredentialAccessLog,
    DiscountCode,
    DiscountRedemption,
    Holiday,
    Order,
    OrderItem,
    OrderItemEvent,
    OrderSupportIdentifier,
    Review,
    UnpaidExpirySweep,
)
from apps.orders.review_admin import ReviewAdmin
from apps.orders.selectors import grouped_items, item_numbers
from apps.orders.services import (
    DELIVERY_LINES,
    PAID_CANCELLATIONS,
    DeliveryLine,
    cancel_paid_item,
    delay_supply,
    deliver_item,
    delivery_content,
    find_support_order,
    input_escalation_cutoff,
    input_timeout_day,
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
)
from apps.payments.models import Payment, Refund

admin.site.register(Review, ReviewAdmin)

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


def _stopped_time(item: OrderItem) -> str:
    """What was left, or how late it was, when the clock stopped; frozen until it restarts."""
    if item.due_at is None or item.sla_paused_at is None:
        return ""
    seconds = (item.due_at - item.sla_paused_at).total_seconds()
    label = _("از مهلت گذشته") if seconds <= 0 else _("مانده")
    return f"{format_countdown(abs(int(seconds)))} {label}"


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
            "label": label,
            "count": counts[name],
            "tone": tone if counts[name] else "closed",
            "url": url,
        }
        for name, label, tone, url in tiles
    ]


def queue_tab(request: HttpRequest) -> str:
    # A search looks through every order: the one a customer asks about may sit in any tab.
    if request.GET.get("q", "").strip():
        return "all"
    value = request.GET.get("tab", "queued")
    tabs = {*_QUEUE_STATES, "renewals", "all"}
    # Refunds answer only an operator who may see refunds, whatever link was followed.
    if request.user.has_perm("payments.view_refund"):
        tabs.add("refunds")
    return value if value in tabs else "queued"


# The operator's next step, by the state apps/orders/status.py ranks first.
_NEXT_WORDS = {
    "late": _("دیر شده: تحویل بدهید"),
    "queued": _("تحویل بدهید"),
    "replacement": _("درخواست تعویض را بررسی کنید"),
    "refund_owed": _("بازپرداخت %(owed)s را واریز کنید"),
    "awaiting_input": _("اطلاعات فعال‌سازی را در تلگرام پیگیری کنید"),
    "unpaid": _("پرداخت را در تلگرام پیگیری کنید"),
}


def _next_step(
    items: Iterable[OrderItem], unpaid_until: datetime, at: datetime
) -> dict[str, str] | None:
    """The one line above an order's items: every item counts, whatever the tab shows."""
    states, owed = [], Decimal(0)
    for item in items:
        # A holiday's stopped item asks nothing until it ends, so it never hides work that waits.
        if item.status == OrderItem.Status.QUEUED and item.sla_paused_at is not None:
            continue
        refund = getattr(item, "refund", None)
        state = order_status.item_state(item, refund, unpaid_until, at)
        states.append(state)
        if state == "refund_owed" and refund is not None:
            owed += refund.amount
    first = order_status.operator_next(states)
    if first is None:
        return None
    words = _NEXT_WORDS[first]
    text = words % {"owed": panel_toman(owed)} if first == "refund_owed" else str(words)
    return {"text": text, "tone": order_status.STATES[first][1]}


class OrderChangeList(ChangeList):
    # The header's «نمایش همه»: a bare "?" opens the default tab, the delivery queue.
    show_all_query = "tab=all"

    def get_ordering(self, request: HttpRequest, queryset: QuerySet[Order]) -> Any:
        if "o" not in request.GET and queue_tab(request) != "all":
            return queryset.query.order_by
        return super().get_ordering(request, queryset)

    def get_filters_params(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        result = super().get_filters_params(params)
        result.pop("tab", None)
        return result


class OrderItemInline(TabularInline):
    model = OrderItem
    fields = (
        "purchase",
        "status_pill",
        "sale_amount",
        "cost_amount",
        "cancel_reason",
        "refund_state",
        "input_reveal",
        "delivery",
    )
    readonly_fields = fields
    extra = 0
    can_delete = False
    classes = ("order-items",)
    show_title = False

    def get_queryset(self, request: HttpRequest) -> QuerySet[OrderItem]:
        return (
            super().get_queryset(request).defer("customer_input").select_related("refund", "order")
        )

    @admin.display(description=_("وضعیت"))
    def status_pill(self, obj: OrderItem) -> str:
        return format_html(
            '<span class="order-status" data-tone="{}" data-state="{}">{}</span>',
            order_status.item_tone(obj),
            obj.status,
            obj.get_status_display(),
        )

    @admin.display(description=_("بازپرداخت"))
    def refund_state(self, obj: OrderItem) -> str:
        refund = getattr(obj, "refund", None)
        if refund is None:
            return "—"
        tone = "attention" if refund.status == refund.Status.OWED else "closed"
        return format_html(
            '<span class="order-status" data-tone="{}">{}، {}</span>',
            tone,
            panel_toman(refund.amount),
            refund.get_status_display(),
        )

    def has_add_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    # Set per request: the admin builds a fresh inline for each one (get_inline_instances).
    may_act = may_refund = False

    def get_formset(self, request: HttpRequest, obj: Any = None, **kwargs: Any) -> Any:
        # The pages behind the action links refuse without change rights, so a viewer gets none.
        self.may_act = request.user.has_perms(["orders.change_order", "orders.change_orderitem"])
        self.may_refund = self.may_act and request.user.has_perm("payments.add_refund")
        return super().get_formset(request, obj, **kwargs)

    @admin.display(description=_("اطلاعات فعال‌سازی"))
    def input_reveal(self, obj: OrderItem) -> str:
        if not obj.product_snapshot.get("requires_customer_input"):
            return "—"
        return format_html(
            '<button type="submit" formmethod="post" formaction="{}" '
            'class="order-input-action" data-customer-input-reveal>{}</button>',
            reverse("admin:orders_order_reveal_customer_input", args=[obj.order_id, obj.pk]),
            _("نمایش اطلاعات"),
        )

    @admin.display(description=_("محصول و پلن زمان خرید"))
    def purchase(self, obj: OrderItem) -> str:
        return format_html(
            '<span class="order-purchase"><bdi>{}</bdi><span><bdi>{}</bdi></span></span>',
            obj.product_snapshot["name"],
            obj.product_snapshot["plan_title"],
        )

    @admin.display(description=_("قیمت فروش زمان خرید"))
    def sale_amount(self, obj: OrderItem) -> str:
        return panel_toman(obj.price_snapshot)

    @admin.display(description=_("قیمت تأمین زمان خرید"))
    def cost_amount(self, obj: OrderItem) -> str:
        return panel_toman(obj.cost_snapshot)

    @admin.display(description=_("تحویل"))
    def delivery(self, obj: OrderItem) -> str:
        if not self.may_act and obj.delivered_at is None:
            return "—"
        if obj.status == OrderItem.Status.QUEUED and holiday.clock_allows_delivery(obj):
            return format_html(
                '<a class="order-input-action" href="{}">{}</a>',
                reverse("admin:orders_order_deliver", args=[obj.order_id, obj.pk]),
                _("تحویل"),
            )
        if obj.status in (OrderItem.Status.AWAITING_INPUT, OrderItem.Status.QUEUED):
            if not self.may_refund:
                return "—"
            return format_html(
                '<a class="order-input-action" data-danger href="{}">{}</a>',
                reverse("admin:orders_order_deliver", args=[obj.order_id, obj.pk]),
                _("لغو و بازپرداخت"),
            )
        if obj.delivered_at is None:
            return "—"
        reveal = format_html(
            '<button type="submit" formmethod="post" formaction="{}" '
            'class="order-input-action" data-delivery-reveal>{}</button>',
            reverse("admin:orders_order_reveal_delivery", args=[obj.order_id, obj.pk]),
            _("نمایش اطلاعات تحویل"),
        )
        if not self.may_act:
            return reveal
        if obj.status == OrderItem.Status.DELIVERED:
            claim = _("درخواست تعویض")
        elif obj.status == OrderItem.Status.REPLACEMENT_REQUESTED:
            claim = _("تعویض یا رد درخواست")
        else:
            return reveal
        return format_html(
            '{} <a class="order-input-action" href="{}">{}</a>',
            reveal,
            reverse("admin:orders_order_deliver", args=[obj.order_id, obj.pk]),
            claim,
        )


class DeliveryForm(forms.Form):
    expected_event_id = forms.IntegerField(widget=forms.HiddenInput)
    note = forms.CharField(
        label=_("یادداشت برای مشتری"),
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    expires_on = forms.CharField(
        label=_("پایان اشتراک"),
        required=False,
        max_length=10,
        help_text=_("تاریخ شمسی، مثل ۱۴۰۵/۰۹/۱۵. خالی = اشتراک بی‌پایان."),
        widget=forms.TextInput(
            attrs={
                "dir": "ltr",
                "inputmode": "numeric",
                "autocomplete": "off",
                "data-format": "date",
            }
        ),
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
            self.fields["actual_cost"].label = _("هزینه‌ی تأمین اضافه (تومان)")
        for n in range(DELIVERY_LINES):
            number = to_panel_digits(n + 1)
            self.fields[f"title_{n}"] = forms.CharField(
                label=_("عنوان %(n)s") % {"n": number}, required=False, max_length=100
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

    def lines(self) -> list[tuple[forms.BoundField, forms.BoundField]]:
        return [(self[f"title_{n}"], self[f"value_{n}"]) for n in range(DELIVERY_LINES)]

    def clean_expires_on(self) -> date | None:
        text = to_latin_digits(self.cleaned_data["expires_on"]).strip()
        if not text:
            return None
        found = re.fullmatch(r"(\d{4})/(\d{1,2})/(\d{1,2})", text)
        try:
            if found is None:
                raise ValueError
            return cast(date, jdatetime.date(*map(int, found.groups())).togregorian())
        except ValueError:
            raise ValidationError(
                _("تاریخ را به شکل سال/ماه/روز بنویسید، مثل ۱۴۰۵/۰۹/۱۵.")
            ) from None

    def clean(self) -> dict[str, Any]:
        data = self.cleaned_data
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
                self.add_error(None, error)
        return data


def _private(response: HttpResponse, referrer: str = "no-referrer") -> HttpResponse:
    # Deliberately send identity to bypass Django gzip despite RFC 9110's SHOULD NOT.
    response["Content-Encoding"] = "identity"
    response["X-Robots-Tag"] = "noindex, nofollow"
    # A page that posts needs same-origin: under no-referrer the browser sends Origin: null,
    # which Django's CSRF check refuses.
    response["Referrer-Policy"] = referrer
    return response


@admin.register(Order)
class OrderAdmin(ModelAdmin):
    change_form_template = "admin/orders/change_form.html"
    change_list_template = "admin/orders/order/change_list.html"
    list_display = ("number", "customer", "amount", "queue_work", "placed")
    list_per_page = 25
    list_max_show_all = 0
    show_full_result_count = False
    search_fields = ("=order_number", "user__phone", "user__email")
    search_help_text = _("شماره‌ی سفارش، نام محصول، مشتری یا پیگیری پرداخت")
    palette_private = True
    ordering = ("-created_at", "-pk")
    actions = None
    inlines = (OrderItemInline,)
    readonly_fields = (
        "number",
        "customer",
        "channel",
        "placed",
        "subtotal_amount",
        "discount",
        "amount",
        "queue_work",
    )
    # What to do next and by when comes first: it is what the operator opens an order for.
    fieldsets = (
        (_("انجام سفارش"), {"fields": ("queue_work",)}),
        (_("مشخصات سفارش"), {"fields": (("number", "customer"), ("channel", "placed"))}),
        (_("مبلغ‌های سفارش"), {"fields": (("subtotal_amount", "discount", "amount"),)}),
    )
    change_form_after_template = "admin/orders/history.html"

    def get_urls(self) -> Any:
        return [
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
            "title": _("جستجوی شناسه‌ی پشتیبانی"),
            "outcome": outcome,
        }
        if order is not None:
            inline = OrderItemInline(Order, self.admin_site)
            items = order.items.defer("customer_input").select_related("refund", "order")
            context.update(
                order=order,
                placed=self.placed(order),
                amount=self.amount(order),
                discount=self.discount(order),
                items=[
                    {
                        "purchase": inline.purchase(item),
                        "status": inline.status_pill(item),
                        "refund": inline.refund_state(item),
                    }
                    for item in items
                ],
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
            referrer="same-origin",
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
        context: dict[str, Any] = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": _("گزارش سفارش‌ها"),
            "periods": [(name, label) for name, (label, _days) in order_report.PERIODS.items()],
            "period": key,
            "start": start,
            "work": queue_overview(user),
            "money": order_report.money(start, orders) if sees_money else None,
            "groups": order_report.grouped_orders(start, orders),
            "products": order_report.top_products(start, orders),
            "row_limit": order_report.GROUP_ROWS,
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
                "length": format_countdown(
                    int((cast(datetime, row.ended_at) - row.started_at).total_seconds())
                ),
            }
            for row in past_holidays
        ]
        if stale_end and any(stale_end == str(row.pk) for row in past_holidays):
            error = str(
                _("تعطیلی دیگری شروع شده است.") if facts["opened"] is not None else reopened
            )
        response = render(
            request,
            "admin/orders/holiday.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.opts,
                "title": _("تعطیلی فروشگاه"),
                "facts": facts,
                "elapsed": (
                    format_countdown(int(facts["elapsed"].total_seconds()))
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
        return _private(response, referrer="same-origin")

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
                "opts": self.opts,
                "order": order,
                "title": _("تطبیق شناسه‌ی پشتیبانی"),
                "matched": matched,
            },
            status=503 if matched is None else 200,
        )
        response["Referrer-Policy"] = "no-referrer"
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
                    _(
                        "وضعیت محصول تغییر کرده است. صفحه را دوباره باز کنید تا وضعیت فعلی را ببینید."
                    )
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
                    "opts": self.opts,
                    "order": order,
                    "title": _("اطلاعات فعال‌سازی"),
                    "error": " ".join(error.messages),
                },
                status=400,
            )
        return redirect("admin:orders_order_change", order_id)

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
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        actions: dict[str, tuple[Callable[..., OrderItem], Any]] = {
            "claim": (open_claim, _("درخواست تعویض")),
            "reject": (reject_claim, _("رد درخواست تعویض")),
            "delay": (delay_supply, _("تأخیر تأمین")),
            "cancel": (cancel_paid_item, _("لغو و بازپرداخت")),
        }
        if action not in actions:
            raise Http404
        if action == "cancel" and not request.user.has_perm("payments.add_refund"):
            raise PermissionDenied
        service, title = actions[action]
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        get_object_or_404(OrderItem.objects.only("pk"), pk=item_id, order_id=order_id)
        changes: dict[str, Any] = {}
        try:
            try:
                expected = int(request.POST.get("expected_event_id", ""))
            except ValueError:
                raise ValidationError(
                    _(
                        "وضعیت محصول تغییر کرده است. صفحه را دوباره باز کنید تا وضعیت فعلی را ببینید."
                    )
                ) from None
            if action == "delay":
                try:
                    changes["hours"] = int(to_latin_digits(request.POST.get("hours", "")).strip())
                except ValueError:
                    raise ValidationError(
                        _("برای تمدید مهلت، عددی از ۱ تا ۷۲ ساعت وارد کنید.")
                    ) from None
            if action in ("claim", "cancel"):
                changes["reason"] = request.POST.get("reason", "")
            service(
                order_id=order_id,
                item_id=item_id,
                actor=cast(User, request.user),
                expected_event_id=expected,
                note=request.POST.get("note", ""),
                **changes,
            )
        except ValidationError as error:
            return render(
                request,
                "admin/orders/input_action_error.html",
                {
                    **self.admin_site.each_context(request),
                    "opts": self.opts,
                    "order": order,
                    "title": title,
                    "error": " ".join(error.messages),
                },
                status=400,
            )
        if action in ("reject", "cancel"):
            return redirect("admin:orders_order_change", order_id)
        return redirect("admin:orders_order_deliver", order_id, item_id)

    def reveal_view(
        self, request: HttpRequest, order_id: int, item_id: int, target: str
    ) -> HttpResponse:
        # Refused before any lookup, so an unpermitted account cannot tell which orders exist.
        inline = OrderItemInline(Order, self.admin_site)
        if not (self.has_view_permission(request) and inline.has_view_permission(request)):
            raise PermissionDenied
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        item = get_object_or_404(
            OrderItem.objects.defer("customer_input"), pk=item_id, order_id=order_id
        )
        if request.method == "GET":
            return redirect("admin:orders_order_change", order_id)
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
        item = get_object_or_404(
            OrderItem.objects.defer("customer_input").select_related("plan__product"),
            pk=item_id,
            order_id=order_id,
        )
        event_id = item.events.order_by("-pk").values_list("pk", flat=True).first()
        # deliver (A5), claim (A9) and replace (A10a) are separate services; the page
        # only chooses which one this item's status allows.
        # The rule deliver_item keeps: a stopped clock is a holiday's, and may still be delivered.
        mode = {
            OrderItem.Status.QUEUED: "deliver" if holiday.clock_allows_delivery(item) else None,
            OrderItem.Status.DELIVERED: "claim",
            OrderItem.Status.REPLACEMENT_REQUESTED: "replace",
        }.get(cast(OrderItem.Status, item.status))
        if mode == "replace":
            expires, cost = item.expires_at, 0
        else:
            days = item.product_snapshot.get("duration_days")
            start = timezone.localdate()
            # A renewal continues the renewed subscription while it still runs.
            renewed_end = (
                OrderItem.objects.filter(pk=item.renews_id)
                .values_list("expires_at", flat=True)
                .first()
                if item.renews_id
                else None
            )
            if renewed_end and renewed_end >= start:
                start = renewed_end
            expires = start + timedelta(days=days) if days else None
            cost = int(item.cost_snapshot)
        form = DeliveryForm(
            request.POST if request.method == "POST" else None,
            initial={
                "expected_event_id": event_id,
                "expires_on": panel_jalali(expires, with_month_name=False),
                "actual_cost": to_panel_digits(cost),
            },
            warranty=item.product_snapshot.get("warranty"),
            replacement=mode == "replace",
        )
        step, preview, error = request.POST.get("step", ""), None, ""
        can_deliver = mode in ("deliver", "replace")
        if request.method == "POST" and form.is_valid():
            content = form.cleaned_data["content"]
            if step == "preview" and not can_deliver:
                error = str(_("در وضعیت فعلی نمی‌توانید اطلاعات تحویل را ثبت کنید."))
            elif step == "preview" and form.cleaned_data["expected_event_id"] != event_id:
                # A preview of a page the item has moved past would only be refused at confirm.
                error = str(
                    _(
                        "وضعیت محصول تغییر کرده است. صفحه را دوباره باز کنید تا وضعیت فعلی را ببینید."
                    )
                )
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
                    return redirect("admin:orders_order_change", order_id)
        claim_event = (
            item.events.filter(to_status=OrderItem.Status.REPLACEMENT_REQUESTED)
            .order_by("-pk")
            .first()
            if mode == "replace"
            else None
        )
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
                "opts": self.opts,
                "title": {
                    "claim": _("درخواست تعویض"),
                    "replace": _("تعویض محصول"),
                }.get(mode or "", _("تحویل محصول")),
                "order": order,
                "item": item,
                "item_number": item_numbers([order.pk])[item.pk],
                "form": form,
                "preview": preview,
                "error": error,
                "event_id": event_id,
                "bank_ref": bank_ref,
                "can_deliver": can_deliver,
                "mode": mode,
                "paused_left": _stopped_time(item) if item.sla_paused_at else "",
                "claim_choices": (
                    [
                        (reason, OrderItemEvent.ClaimReason(reason).label)
                        for reason in operator_claim_reasons(item)
                    ]
                    if mode == "claim"
                    else []
                ),
                "claim_reason": claim_event.get_claim_reason_display() if claim_event else "",
                "claim_note": claim_event.note if claim_event else "",
                "claim_actor": claim_event.get_actor_display() if claim_event else "",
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
            status=400 if error or form.errors else 200,
        )
        return _private(response, referrer="same-origin")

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
        names = [
            ("unpaid", _("منتظر پرداخت")),
            ("queued", _("در صف تحویل")),
            ("waiting", _("منتظر اطلاعات مشتری")),
            ("claims", _("درخواست تعویض")),
            ("renewals", _("تمدید")),
        ]
        flags["renewals"] = _has_renewal()
        if request.user.has_perm("payments.view_refund"):
            flags["refunds"] = _owes_refund()
            names.append(("refunds", _("بازپرداخت در انتظار واریز")))
        counts = base.aggregate(**{name: Count("pk", filter=flag) for name, flag in flags.items()})
        tabs = []
        for name, label in (*names, ("all", _("همه‌ی سفارش‌ها"))):
            params = request.GET.copy()
            for key in ("p", "o", "all"):
                params.pop(key, None)
            params["tab"] = name
            tabs.append(
                {
                    "name": name,
                    "label": label,
                    "url": "?" + params.urlencode(),
                    "count": counts.get(name),
                }
            )
        state = UnpaidExpirySweep.objects.filter(pk=1).first()
        pending = OrderItem.objects.filter(
            order_id=OuterRef("pk"), status=OrderItem.Status.PENDING_PAYMENT
        )
        backlog = (
            Order.objects.filter(unpaid_expires_at__lte=timezone.now())
            .filter(Exists(pending))
            .count()
        )
        context = {
            **(extra_context or {}),
            "queue_counts": counts,
            "queue_tabs": tabs,
            "queue_tab": queue_tab(request),
            "queue_as_of": at,
            "expiry_state": state,
            "expiry_backlog": backlog,
            "expiry_stale": state is None
            or timezone.now() - state.last_success_at > timedelta(minutes=3),
        }
        return super().changelist_view(request, extra_context=context)

    def get_changelist(self, request: HttpRequest, **kwargs: Any) -> type[ChangeList]:
        return OrderChangeList

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[Order], search_term: str
    ) -> tuple[QuerySet[Order], bool]:
        raw = (search_term or "").strip()[:120]
        if not raw:
            return queryset, False
        latin = to_latin_digits(raw)
        order_digits = re.sub(r"^(?:#|سفارش\s*)+", "", latin).strip()
        cond = Q(pk__in=[])

        if order_digits.isascii() and order_digits.isdigit() and len(order_digits) <= 18:
            number = int(order_digits)
            if number <= 9_223_372_036_854_775_807:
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
            cond |= Q(user__email__icontains=raw) | Q(placement_email__icontains=raw)
            handle = raw.lstrip("@").strip()
            if handle:
                cond |= Q(user__telegram_username__icontains=handle)
            if latin.isascii() and latin.isdigit() and len(latin) <= 18:
                cond |= Q(user__telegram_id=int(latin))

        if request.user.has_perm("payments.view_payment"):
            pay_q = Q(bank_ref__icontains=latin)
            if raw != latin:
                pay_q |= Q(bank_ref__icontains=raw)
            cond |= Q(Exists(Payment.objects.filter(order_id=OuterRef("pk")).filter(pay_q)))

        if request.user.has_perm("payments.view_refund"):
            refund_q = Q(bank_ref__icontains=latin)
            if raw != latin:
                refund_q |= Q(bank_ref__icontains=raw)
            if latin.isascii() and latin.isdigit() and len(latin) == 4:
                refund_q |= Q(destination_last4=latin)
            cond |= Q(
                Exists(Refund.objects.filter(order_item__order_id=OuterRef("pk")).filter(refund_q))
            )

        return queryset.filter(cond), False

    def palette_search_result(
        self, request: HttpRequest, obj: Order, default_description: str
    ) -> PanelSearchResult:
        number_label = f"#{to_panel_digits(obj.order_number)}"
        title = (
            f"{number_label} · {obj.user}"
            if request.user.has_perm("accounts.view_user")
            else f"{number_label} · {panel_toman(obj.total_amount)}"
        )
        return PanelSearchResult(
            title=title,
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
            if request.user.has_perms(["orders.change_order", "orders.change_orderitem"]):
                latest = dict(
                    OrderItemEvent.objects.filter(order_item__order=obj)
                    .values("order_item_id")
                    .annotate(event_id=Max("pk"))
                    .values_list("order_item_id", "event_id")
                )
                controls = []
                for item in obj.items.all():
                    if item.status == OrderItem.Status.QUEUED:
                        action, label = "request", _("درخواست اطلاعات از مشتری")
                    elif item.status == OrderItem.Status.AWAITING_INPUT:
                        action = "receive" if item.due_at is None else "resume"
                        label = _("ثبت دریافت اطلاعات")
                    else:
                        continue
                    controls.append(
                        {
                            "item": item,
                            "event_id": latest.get(item.pk),
                            "action": action,
                            "label": label,
                        }
                    )
                context["input_controls"] = controls
            context["purchase_groups"] = grouped_items(obj.items.all())
            context["order_timeline"] = self.history(obj)
            context["item_numbers"] = item_numbers([obj.pk])
            context["input_access_log"] = (
                CredentialAccessLog.objects.filter(order_item__order_id=obj.pk)
                .select_related("user")
                .annotate(item_name=_ITEM_NAME, item_plan=_ITEM_PLAN)
            )
        return super().render_change_form(request, context, add, change, form_url, obj)

    def get_queryset(self, request: HttpRequest) -> QuerySet[Order]:
        queryset = super().get_queryset(request)
        items = OrderItem.objects.defer("customer_input", "renews__customer_input").select_related(
            "plan__product", "refund", "renews__order"
        )
        tab_filters = False
        if request.resolver_match and request.resolver_match.url_name == "orders_order_changelist":
            tab = queue_tab(request)
            if tab == "refunds":
                # Each order once, by its oldest refund still owed.
                owed = Q(refund__status=Refund.Status.OWED)
                tab_filters = True
                items = items.filter(owed)
                queryset = queryset.filter(_owes_refund())
                queryset = queryset.annotate(
                    queue_first=Min(
                        "items__refund__created_at",
                        filter=Q(items__refund__status=Refund.Status.OWED),
                    )
                ).order_by("queue_first", "pk")
            elif tab == "renewals":
                tab_filters = True
                items = items.filter(**_RENEWAL_WORK)
                queryset = queryset.filter(_has_renewal())
            elif tab in _QUEUE_STATES:
                state = _QUEUE_STATES[tab]
                tab_filters = True
                items = items.filter(status=state)
                queryset = queryset.filter(
                    Exists(OrderItem.objects.filter(order_id=OuterRef("pk"), status=state))
                )
                if tab == "unpaid":
                    queryset = queryset.order_by("unpaid_expires_at", "pk")
                elif tab == "queued":
                    # Running clocks lead; a holiday's stopped ones follow, by their own deadlines.
                    items = items.order_by(
                        Case(When(sla_paused_at__isnull=True, then=0), default=1),
                        F("due_at").asc(nulls_last=True),
                        "pk",
                    )
                    queued_now = Q(items__status=state)
                    queryset = queryset.annotate(
                        running_first=Min(
                            "items__due_at",
                            filter=queued_now & Q(items__sla_paused_at__isnull=True),
                        ),
                        paused_first=Min(
                            "items__due_at",
                            filter=queued_now & Q(items__sla_paused_at__isnull=False),
                        ),
                    ).order_by(
                        F("running_first").asc(nulls_last=True),
                        F("paused_first").asc(nulls_last=True),
                        "pk",
                    )
                else:
                    field = _QUEUE_ORDER[tab]
                    items = items.order_by(F(field).asc(nulls_last=True), "pk")
                    queryset = queryset.annotate(
                        queue_first=Min(f"items__{field}", filter=Q(items__status=state))
                    ).order_by(F("queue_first").asc(nulls_last=True), "pk")
        prefetches = [Prefetch("items", queryset=items)]
        if tab_filters:
            # A tab shows one kind of item, but the next step weighs all of them.
            every = OrderItem.objects.defer("customer_input").select_related("refund")
            prefetches.append(Prefetch("items", queryset=every, to_attr="every_item"))
        return queryset.select_related("user").prefetch_related(*prefetches)

    @admin.display(description=_("محصول و مهلت"))
    def queue_work(self, obj: Order) -> str:
        at = timezone.now()
        stale_before = input_escalation_cutoff(at)
        rows = []
        for item in obj.items.all():
            kind, text, since = "neutral", "", None
            cancel_on, stale = None, False
            if item.status == OrderItem.Status.AWAITING_INPUT and item.input_requested_at:
                cancel_on = input_timeout_day(item.input_requested_at)
                stale = item.input_requested_at < stale_before
            if item.status == OrderItem.Status.AWAITING_INPUT and item.sla_paused_at is None:
                text, since = str(_("در انتظار از")), item.input_requested_at
            else:
                deadline = (
                    obj.unpaid_expires_at
                    if item.status == OrderItem.Status.PENDING_PAYMENT
                    else item.due_at
                )
                if item.status not in {
                    OrderItem.Status.PENDING_PAYMENT,
                    OrderItem.Status.QUEUED,
                    OrderItem.Status.AWAITING_INPUT,
                }:
                    deadline = None
                if deadline is not None:
                    paused = item.sla_paused_at is not None and item.status in {
                        OrderItem.Status.QUEUED,
                        OrderItem.Status.AWAITING_INPUT,
                    }
                    reference = at
                    if paused and item.sla_paused_at is not None:
                        reference = item.sla_paused_at
                    seconds = (deadline - reference).total_seconds()
                    kind = "paused" if paused else ("overdue" if seconds <= 0 else "remaining")
                    label = _("از مهلت گذشته") if seconds <= 0 else _("مانده")
                    text = f"{format_countdown(abs(int(seconds)))} {label}"
                    if paused and item.status == OrderItem.Status.QUEUED:
                        text = str(_("در تعطیلی")) + "، " + text
                    elif paused:
                        text = str(_("متوقف تا دریافت اطلاعات")) + "، " + text
                elif item.status == OrderItem.Status.QUEUED:
                    text = str(_("مهلت ثبت نشده است"))
            refund = getattr(item, "refund", None)
            state = order_status.item_state(item, refund, obj.unpaid_expires_at, at)
            tone = order_status.panel_tone(item, state)
            rows.append(
                {
                    "item": item,
                    "kind": kind,
                    "text": text,
                    "since": since,
                    "tone": tone,
                    "cancel_on": cancel_on,
                    "stale": stale,
                }
            )
        every = getattr(obj, "every_item", None)
        return render_to_string(
            "admin/orders/queue_items.html",
            {
                "queue_items": rows,
                "next": _next_step(
                    obj.items.all() if every is None else every, obj.unpaid_expires_at, at
                ),
            },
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
            '<span class="order-number">{}</span><span class="order-list-mobile">'
            "<span>{}</span><strong>{}</strong></span>",
            to_panel_digits(obj.order_number),
            self.customer(obj),
            self.amount(obj),
        )

    @admin.display(description=_("مشتری"))
    def customer(self, obj: Order) -> str:
        who = str(obj.user)
        return format_html(
            '<bdi class="order-customer{}" dir="ltr">{}</bdi>',
            " order-customer--number" if who.isdigit() else "",
            who,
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
        states = dict.fromkeys(
            (order_status.item_tone(item), item.status, item.get_status_display())
            for item in obj.items.all()
        )
        return format_html_join(
            " ", '<span class="order-status" data-tone="{}" data-state="{}">{}</span>', states
        )

    @admin.display(description=_("زمان ثبت"), ordering="created_at")
    def placed(self, obj: Order) -> str:
        return panel_moment(obj.created_at)

    @admin.display(description=_("سابقه‌ی سفارش"))
    def history(self, obj: Order) -> str:
        numbers = item_numbers([obj.pk])
        events = (
            OrderItemEvent.objects.filter(order_item__order=obj)
            .annotate(item_name=_ITEM_NAME, item_plan=_ITEM_PLAN)
            .order_by("created_at", "pk")
        )
        rows = format_html_join(
            "",
            '<li><div class="order-timeline__head">{}<span>{}</span></div>'
            '<p class="order-timeline__meta">{}، {}، {}، {}</p>'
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
                    format_html(
                        "<bdi>{}</bdi>، <bdi>{}</bdi>", event.item_name or "", event.item_plan or ""
                    ),
                    _("محصول %(number)s")
                    % {"number": to_panel_digits(numbers[event.order_item_id])},
                    event.get_actor_display(),
                    (
                        _("وضعیت قبلی: %(state)s") % {"state": event.get_from_status_display()}
                        if event.from_status
                        else _("ثبت سفارش")
                    ),
                    " · ".join(filter(None, (event.get_claim_reason_display(), event.note))),
                )
                for event in events
            ),
        )
        if not rows:
            return str(_("برای این سفارش هنوز چیزی ثبت نشده است."))
        return format_html('<ol class="order-timeline">{}</ol>', rows)


class DiscountForm(forms.ModelForm):
    # In Meta, not __init__: a view-only operator's form has no fields, and the
    # read-only page takes its labels and help from here too.
    class Meta:
        model = DiscountCode
        fields = (
            "code",
            "kind",
            "value",
            "scope",
            "products",
            "max_uses",
            "per_user_limit",
            "min_order_amount",
            "valid_from",
            "valid_until",
            "is_active",
        )
        labels = {"value": _("میزان تخفیف"), "scope": _("روی کدام محصولات")}
        help_texts = {
            "value": _("تخفیف درصدی به درصد، تخفیف ثابت به تومان."),
            "max_uses": _(
                "خالی = نامحدود. هر سفارش یک استفاده حساب می‌شود. اگر سفارش پیش از پرداخت لغو شود، یا همه‌ی"
                " محصولات مشمول تخفیفش پیش از تحویل لغو شوند، آن استفاده آزاد می‌شود."
            ),
            "per_user_limit": _("خالی = نامحدود"),
            "min_order_amount": _(
                "جمع کل سفارش پیش از این کد، حتی اگر کد فقط شامل بعضی محصولات باشد. خالی = بدون حداقل"
            ),
            "valid_from": _("خالی = از همین حالا"),
            "valid_until": _("خالی = بدون پایان"),
            "is_active": _(
                "برای از کار انداختن کد، این تیک را بردارید. کدی که در سفارشی به کار رفته پاک نمی‌شود،"
                " چون سفارش به آن وابسته است."
            ),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if "code" in self.fields:
            self.fields["code"].widget.attrs.update(
                {"dir": "ltr", "autocapitalize": "characters", "data-format": "code"}
            )

    def clean_code(self) -> str:
        code = str(self.cleaned_data["code"]).strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{4,8}", code):
            raise forms.ValidationError(_("کد باید ۴ تا ۸ حرف لاتین یا رقم باشد."))
        return code

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        for name in ("value", "max_uses", "per_user_limit"):
            if cleaned.get(name) is not None and cleaned[name] <= 0:
                self.add_error(name, _("عددی بزرگ‌تر از صفر وارد کنید."))
        value = cleaned.get("value")
        if cleaned.get("kind") == DiscountCode.Kind.PERCENT and value is not None:
            if value > 100:
                self.add_error(
                    "value",
                    _(
                        "درصد تخفیف بیشتر از ۱۰۰ نمی‌شود. برای تخفیف به تومان، نوع «مبلغ ثابت» را"
                        " انتخاب کنید."
                    ),
                )
            elif value == 100 and cleaned.get("scope") == DiscountCode.Scope.ALL:
                # The shop places no order with a zero total (orders.services._price).
                self.add_error(
                    "value",
                    _(
                        "سفارش با مبلغ صفر ثبت نمی‌شود. درصد را کمتر کنید یا فقط بعضی محصولات را"
                        " انتخاب کنید."
                    ),
                )
        minimum = cleaned.get("min_order_amount")
        if minimum is not None and minimum < 0:
            self.add_error("min_order_amount", _("صفر یا عددی بزرگ‌تر وارد کنید."))
        start, end = cleaned.get("valid_from"), cleaned.get("valid_until")
        if start and end and start >= end:
            self.add_error("valid_until", _("پایان اعتبار باید بعد از شروع باشد."))
        if cleaned.get("scope") == DiscountCode.Scope.SELECTED and not cleaned.get("products"):
            self.add_error("products", _("دست‌کم یک محصول انتخاب کنید."))
        return cleaned


class RedemptionInline(TabularInline):
    model = DiscountRedemption
    fields = ("order", "user", "discount_amount", "used", "released")
    readonly_fields = fields
    extra = 0
    can_delete = False
    # The row's own title repeated its order in a second form, above the column that shows it.
    show_title = False

    def has_add_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def get_queryset(self, request: HttpRequest) -> QuerySet[DiscountRedemption]:
        # Each row links its order and customer.
        return super().get_queryset(request).select_related("order", "user")

    @admin.display(description=_("مبلغ تخفیف"))
    def discount_amount(self, obj: DiscountRedemption) -> str:
        return panel_toman(obj.amount)

    @admin.display(description=_("زمان استفاده"))
    def used(self, obj: DiscountRedemption) -> str:
        return panel_jalali(obj.created_at)

    @admin.display(description=_("زمان آزاد شدن استفاده"))
    def released(self, obj: DiscountRedemption) -> str:
        return panel_jalali(obj.released_at) if obj.released_at else "—"


@admin.register(DiscountCode)
class DiscountAdmin(ModelAdmin):
    form = DiscountForm
    list_display = ("code", "discount_value", "is_active", "active_uses", "limit")
    search_fields = ("code",)
    list_filter = ("is_active", "kind", "scope")
    filter_horizontal = ("products",)
    exclude = ("used_count", "created_at")
    readonly_fields = ("active_uses", "created")
    inlines = (RedemptionInline,)

    # A code not yet saved has no uses, creation time or redemptions to show.
    def get_readonly_fields(self, request: HttpRequest, obj: Any = None) -> Any:
        return super().get_readonly_fields(request, obj) if obj else ()

    def get_inlines(self, request: HttpRequest, obj: Any) -> Any:
        return super().get_inlines(request, obj) if obj else ()

    @admin.display(description=_("تخفیف"))
    def discount_value(self, obj: DiscountCode) -> str:
        if obj.kind == DiscountCode.Kind.PERCENT:
            return to_panel_digits(obj.value) + " " + _("درصد")
        return panel_toman(obj.value)

    @admin.display(description=_("تعداد استفاده، بدون سفارش‌های لغوشده"))
    def active_uses(self, obj: DiscountCode) -> str:
        return to_panel_digits(obj.used_count)

    @admin.display(description=_("حداکثر تعداد استفاده"))
    def limit(self, obj: DiscountCode) -> str:
        return to_panel_digits(obj.max_uses) if obj.max_uses is not None else str(_("بدون محدودیت"))

    @admin.display(description=_("زمان ایجاد"))
    def created(self, obj: DiscountCode) -> str:
        return panel_jalali(obj.created_at)

    def save_model(self, request: HttpRequest, obj: DiscountCode, form: Any, change: bool) -> None:
        # M2M inserts check product foreign keys after saving the code.
        list(
            Product.objects.select_for_update()
            .filter(pk__in=form.cleaned_data["products"])
            .order_by("pk")
        )
        if change:
            obj.used_count = DiscountCode.objects.select_for_update().get(pk=obj.pk).used_count
        super().save_model(request, obj, form, change)

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        # A code an order used stays with that order's record; one never used can go.
        return (
            obj is not None
            and super().has_delete_permission(request, obj)
            and not Order.objects.filter(discount_code=obj).exists()
            and not DiscountRedemption.objects.filter(discount_code=obj).exists()
        )


_SUPPORT_HINT_RE = re.compile(r"^[23456789A-HJ-NP-Za-hj-np-z\s-]{4,20}$")
_SUPPORT_WORDS = ("پشتیبانی", "شناسه", "support", "token", "کد پشتیبانی")


def palette_search_extras(request: HttpRequest, term: str) -> list[PanelSearchResult]:
    """Permission-checked palette shortcuts: POST support lookup and owner-only supplier offers."""
    from urllib.parse import urlencode

    raw = (term or "").strip()[:120]
    if not raw:
        return []
    lowered = raw.lower()
    results: list[PanelSearchResult] = []

    if request.user.has_perm("orders.view_order") or request.user.has_perm("orders.change_order"):
        compact = re.sub(r"[\s-]+", "", raw)
        wants_support = any(word in lowered for word in _SUPPORT_WORDS) or (
            len(compact) >= 6
            and bool(_SUPPORT_HINT_RE.fullmatch(raw))
            and any(ch.isalpha() for ch in compact)
        )
        if wants_support:
            results.append(
                PanelSearchResult(
                    title=str(_("جستجوی شناسه‌ی پشتیبانی")),
                    description=str(_("باز کردن فرم امن بررسی شناسه‌ی پشتیبانی")),
                    link=reverse("admin:orders_order_support_lookup"),
                    icon="person_search",
                    is_private=False,
                )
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
            .select_related("supplier")
            .order_by("usd_equivalent_price", "pk")[:PALETTE_MODEL_LIMIT]
        )
        offers_base = reverse("admin:catalog_product_supplier_offers")
        desc_prefix = str(_("پیشنهاد تأمین‌کننده"))
        for item in offers:
            query = urlencode({"q": item.product_id or item.name[:60]})
            results.append(
                PanelSearchResult(
                    title=item.name[:90],
                    description=f"{desc_prefix} · {item.supplier.label}",
                    link=f"{offers_base}?{query}",
                    icon="storefront",
                    is_private=False,
                )
            )

    return results
