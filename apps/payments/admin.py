import re
from collections.abc import Collection
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from typing import Any, cast
from urllib.parse import urlencode

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from apps.accounts.models import User
from apps.accounts.validators import phone_search_term
from apps.core.admin import NOTHING
from apps.core.admin_lists import ListPageMixin
from apps.core.admin_return import MissingRecordMixin
from apps.core.admin_site import PanelSearchResult
from apps.core.formatting import (
    input_jalali,
    panel_jalali,
    panel_join,
    panel_moment,
    panel_toman,
    panel_weekday,
    to_latin_digits,
    to_panel_digits,
)
from apps.core.panel_links import page_address, read_return_to, with_return_to
from apps.core.templatetags.fa import panel_name
from apps.orders import panel_steps, supply
from apps.orders.admin import OrderAdmin
from apps.orders.models import Order, OrderItem, OrderItemEvent
from apps.orders.panel_steps import Rights
from apps.orders.services import (
    can_pay_order,
    payment_refusal,
    reopened_by_payment,
    undo_payment_refusal,
)
from apps.orders.templatetags.order_tones import payment_tone
from apps.payments.forms import (
    ManualPaymentForm,
    ReconciliationForm,
    RefundTransferForm,
    ReturnedTransferForm,
)
from apps.payments.models import Payment, Refund, ReturnedTransfer
from apps.payments.selectors import (
    reconciliation,
    reference_key,
    reference_matches,
    reference_search,
    sent_together,
)
from apps.payments.services import (
    PAYMENT_UNDONE,
    SENT_EARLY,
    TRANSFER_RETURNED,
    execute_refunds,
    record_manual_payment,
    return_transfer,
    sent_early,
    undo_payment,
)

# Keep the payment presentation downstream of orders, like its services.
admin.site.unregister(Order)


@admin.register(Order)
class PaymentOrderAdmin(OrderAdmin):
    def get_urls(self) -> Any:
        return [
            path(
                "reconciliation/",
                self.admin_site.admin_view(self.reconciliation_view),
                name="orders_order_reconciliation",
            ),
            path(
                "<int:order_id>/refund/",
                self.admin_site.admin_view(self.refund_transfer_view),
                name="orders_order_execute_refunds",
            ),
            path(
                "<int:order_id>/refund/<int:refund_id>/returned/",
                self.admin_site.admin_view(self.return_transfer_view),
                name="orders_order_return_transfer",
            ),
            path(
                "<int:order_id>/payment/",
                self.admin_site.admin_view(self.record_payment_view),
                name="orders_order_record_manual_payment",
            ),
            path(
                "<int:order_id>/payment/<int:payment_id>/undo/",
                self.admin_site.admin_view(self.undo_payment_view),
                name="orders_order_undo_payment",
            ),
        ] + super().get_urls()

    def can_record_payment(self, request: HttpRequest) -> bool:
        return self.has_view_permission(request) and request.user.has_perms(
            ["payments.add_payment", "orders.change_order", "orders.change_orderitem"]
        )

    def viewable_orders(self, request: HttpRequest, pks: Collection[int]) -> set[int]:
        orders = self.get_queryset(request).filter(pk__in=pks).prefetch_related(None)
        return {order.pk for order in orders if self.has_view_permission(request, order)}

    def reference_elsewhere(self, request: HttpRequest, reference: str, order_id: int) -> str:
        others = reference_matches(
            reference, order_id, viewable=partial(self.viewable_orders, request)
        )
        if not others:
            return ""
        numbers = [to_panel_digits(number) for number in others.values() if number is not None]
        return (
            gettext("این شماره‌ی پیگیری برای سفارش %(numbers)s هم ثبت شده است.")
            % {"numbers": panel_join(numbers)}
            if numbers
            else gettext("این شماره‌ی پیگیری برای سفارش دیگری هم ثبت شده است.")
        )

    def reference_caution(
        self, request: HttpRequest, reference: str, order_id: int
    ) -> dict[str, Any]:
        """One transfer can pay for two orders, so this asks and never refuses."""
        said = self.reference_elsewhere(request, reference, order_id)
        if not said:
            return {}
        enough = gettext("مبلغ این واریز باید به اندازه‌ی همه‌ی این سفارش‌ها باشد.")
        return {f"reference {reference_key(reference)}": f"{said} {enough}"}

    @method_decorator(sensitive_post_parameters())
    @method_decorator(sensitive_variables())
    def record_payment_view(self, request: HttpRequest, order_id: int) -> HttpResponse:
        if not self.can_record_payment(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        refusal = payment_refusal(order)
        payable = refusal is None
        late = payable and order.cancelled_at is not None
        units = (
            list(order.items.select_related("plan__product").defer("customer_input"))
            if payable
            else []
        )
        short = supply.short_since_released(order, units)
        form = ManualPaymentForm(request.POST if request.method == "POST" else None)
        cautions: dict[str, Any] = {}
        if form.is_bound and form.is_valid():
            cautions = self.reference_caution(request, form.cleaned_data["bank_ref"], order.pk)
            told = _told(request, cautions)
            try:
                with transaction.atomic():
                    record_manual_payment(
                        order_id=order.pk,
                        actor=cast(User, request.user),
                        amount=form.cleaned_data["amount"],
                        bank_ref=form.cleaned_data["bank_ref"],
                    )
                    if not told:
                        # Only a trial: what is wrong is said before what is merely unusual.
                        transaction.set_rollback(True)
            except ValidationError as error:
                form.add_error(_box_of(error), error)
                cautions = {}
            else:
                if told:
                    self.message_user(request, _("پرداخت ثبت شد."), messages.SUCCESS)
                    # Said again: the form may have been open since before the units were given
                    # back.
                    for note in short:
                        self.message_user(request, note, messages.WARNING)
                    return self._to_order(request, order.pk)
        return render(
            request,
            "admin/orders/manual_payment.html",
            {
                **self.admin_site.each_context(request),
                **self._ways(request, order.pk),
                "title": _("ثبت پرداخت خارج از درگاه"),
                "opts": self.opts,
                "order": order,
                "form": form,
                "cautions": cautions,
                "late": late,
                "by_customer": any(
                    unit.cancel_reason == OrderItem.CancelReason.CUSTOMER_BEFORE_PAYMENT
                    for unit in units
                ),
                "moved": [
                    *(self._newer_order(request, order) if late else []),
                    *short,
                    *(supply.old_terms(order, units) if late else []),
                    *supply.moved_since_ordered(units),
                ],
                "amount": order.total_amount,
                # The service's own refusal, before a form is filled in for nothing.
                "closed": "" if form.is_bound or payable else refusal,
            },
            status=400 if form.is_bound else 200,
        )

    def undo_payment_view(
        self, request: HttpRequest, order_id: int, payment_id: int
    ) -> HttpResponse:
        if not request.user.is_superuser:
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        payment = get_object_or_404(
            order.payments.select_related("matched_by"),
            pk=payment_id,
            method=Payment.Method.MANUAL,
            status__in=[Payment.Status.VERIFIED, Payment.Status.UNDONE],
        )
        told = _("اگر ایمیل یا تلگرام مشتری را داشته باشیم، به او خبر می‌دهیم. لغو برگشت ندارد.")
        after = (
            _("سفارش دوباره بسته می‌شود، چون پیش از ثبت این پرداخت لغو شده بود.")
            if reopened_by_payment(order)
            else _("سفارش از لحظه‌ی لغو تا ۲۴ ساعت منتظر پرداخت می‌ماند.")
        )
        return self._reason_page(
            request,
            order,
            lambda note: undo_payment(
                payment_id=payment.pk, actor=cast(User, request.user), reason=note
            ),
            title=_("لغو ثبت پرداخت"),
            text=_("این کار فقط برای وقتی است که پول برای سفارش دیگری بوده یا اصلاً نرسیده است."),
            closed=(
                PAYMENT_UNDONE
                if payment.status == Payment.Status.UNDONE
                else undo_payment_refusal(order.items.defer("customer_input"))
            ),
            facts=[
                (_("مبلغ"), panel_toman(payment.amount)),
                (
                    _("شماره‌ی پیگیری بانک"),
                    format_html(
                        '<bdi class="order-bank-reference" dir="ltr">{}</bdi>', payment.bank_ref
                    ),
                ),
                (_("زمان ثبت"), panel_moment(payment.created_at)),
                (
                    _("ثبت‌کننده"),
                    format_html('<bdi dir="ltr">{}</bdi>', panel_name(payment.matched_by)),
                ),
            ],
            label=_("دلیل لغو ثبت"),
            missing=_("بنویسید چرا ثبت این پرداخت را لغو می‌کنید."),
            effects=format_html("{} {}", after, told),
            done=_(
                "ثبت پرداخت لغو شد. اگر پول برای سفارش دیگری بود، پرداخت را برای همان ثبت کنید."
            ),
        )

    def _newer_order(self, request: HttpRequest, order: Order) -> list[str]:
        """The site invites the customer of an expired order to place another, so the money may
        be for that one."""
        number = (
            self.get_queryset(request)
            .filter(user_id=order.user_id, pk__gt=order.pk, cancelled_at=None)
            .order_by("-pk")
            .values_list("order_number", flat=True)
            .first()
        )
        if number is None:
            return []
        return [
            gettext(
                "این مشتری بعداً سفارش %(newer)s را هم ثبت کرده است. پیش از ثبت، مطمئن شوید پول برای"
                " سفارش %(this)s است."
            )
            % {"newer": to_panel_digits(number), "this": to_panel_digits(order.order_number)}
        ]

    def panel_rights(self, request: HttpRequest) -> Rights:
        return replace(
            super().panel_rights(request),
            record_payment=self.can_record_payment(request),
            execute_refunds=self.can_execute_refunds(request),
        )

    def can_execute_refunds(self, request: HttpRequest) -> bool:
        return self.has_view_permission(request) and request.user.has_perms(
            [
                "payments.view_refund",
                "payments.change_refund",
                "orders.change_order",
                "orders.change_orderitem",
            ]
        )

    @method_decorator(sensitive_post_parameters())
    @method_decorator(sensitive_variables())
    def refund_transfer_view(self, request: HttpRequest, order_id: int) -> HttpResponse:
        if not self.can_execute_refunds(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        refunds = list(
            Refund.objects.filter(order_item__order=order)
            .select_related("order_item")
            .defer("order_item__customer_input")
        )
        owed = sum(row.amount for row in refunds if row.status == Refund.Status.OWED)
        form = RefundTransferForm(
            request.POST if request.method == "POST" else None, refunds=refunds
        )
        cautions: dict[str, Any] = {}
        early = None
        if form.is_bound and form.is_valid():
            cautions = self.reference_caution(request, form.cleaned_data["bank_ref"], order.pk)
            sent = form.cleaned_data["executed_at"]
            chosen = [row for row in refunds if row.pk in form.cleaned_data["refund_ids"]]
            typed = reference_key(form.cleaned_data["bank_ref"])
            if any(reference_key(row.bank_ref) == typed for row in _returned(order)):
                cautions[f"returned {typed}"] = _(
                    "بانک واریزی را که همین شماره‌ی پیگیری را داشت به حساب فروشگاه برگردانده است."
                )
            if early := sent_early(chosen, sent):
                cautions[f"sent {sent.isoformat()}"] = SENT_EARLY % early
            told = _told(request, cautions)
            try:
                with transaction.atomic():
                    execute_refunds(
                        order_id=order.pk,
                        actor=cast(User, request.user),
                        early=early is not None,
                        **{
                            key: form.cleaned_data[key]
                            for key in (
                                "refund_ids",
                                "amount",
                                "destination_kind",
                                "destination_last4",
                                "bank_ref",
                                "executed_at",
                            )
                        },
                    )
                    if not told:
                        transaction.set_rollback(True)  # As for a payment.
            except ValidationError as error:
                form.add_error(_box_of(error), error)
                cautions = {}
            else:
                if told:
                    self.message_user(request, _("واریز بازپرداخت ثبت شد."), messages.SUCCESS)
                    return self._to_order(request, order.pk)
        return render(
            request,
            "admin/orders/manual_payment.html",
            {
                **self.admin_site.each_context(request),
                **self._ways(request, order.pk),
                "opts": self.opts,
                "order": order,
                "title": _("ثبت واریز بازپرداخت"),
                "form": form,
                "cautions": cautions,
                "refund_transfer": True,
                "amount": owed,
                "closed": "" if form.is_bound or owed else _("بازپرداختی در انتظار واریز نیست."),
            },
            status=400 if form.is_bound else 200,
        )

    @method_decorator(sensitive_variables())
    def return_transfer_view(
        self, request: HttpRequest, order_id: int, refund_id: int
    ) -> HttpResponse:
        if not request.user.is_superuser:
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        order = get_object_or_404(self.get_queryset(request), pk=order_id)
        # A refund whose money never went out has nothing to come back.
        refund = get_object_or_404(
            Refund.objects.filter(order_item__order=order)
            .exclude(status=Refund.Status.OWED, returned=None)
            .distinct(),
            pk=refund_id,
        )
        together = sent_together(
            refund, Refund.objects.filter(order_item__order=order).select_related("order_item")
        )
        latest = OrderItemEvent.objects.filter(order_item=refund.order_item_id).latest("pk")
        form = ReturnedTransferForm(
            request.POST if request.method == "POST" else None,
            initial={"expected_event_id": latest.pk},
        )
        if form.is_bound and form.is_valid():
            try:
                return_transfer(refund_id=refund.pk, actor=request.user, **form.cleaned_data)
            except ValidationError as error:
                form.add_error(_box_of(error), error)
            else:
                self.message_user(
                    request,
                    _("برگشت واریز ثبت شد. این مبلغ دوباره در انتظار واریز است."),
                    messages.SUCCESS,
                )
                return self._to_order(request, order.pk)
        return render(
            request,
            "admin/orders/returned_transfer.html",
            {
                **self.admin_site.each_context(request),
                **self._ways(request, order.pk),
                "opts": self.opts,
                "order": order,
                "title": _("ثبت برگشت واریز"),
                "form": form,
                "refund": refund,
                "amount": sum(row.amount for row in together),
                "products": [row.order_item.product_snapshot["name"] for row in together],
                "elsewhere": self.reference_elsewhere(request, refund.bank_ref, order.pk),
                "closed": "" if refund.status == Refund.Status.EXECUTED else TRANSFER_RETURNED,
            },
            status=400 if form.is_bound else 200,
        )

    @method_decorator(sensitive_variables())
    def reconciliation_view(self, request: HttpRequest) -> HttpResponse:
        if not self.has_view_permission(request) or not request.user.has_perms(
            ["payments.view_payment", "payments.view_refund"]
        ):
            raise PermissionDenied
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        form = ReconciliationForm(
            request.GET if "day" in request.GET else {"day": input_jalali(timezone.localdate())}
        )
        report: dict[str, Any] = {}
        if form.is_valid():
            day = form.cleaned_data["day"]
            report = {
                **reconciliation(day, viewable=partial(self.viewable_orders, request)),
                "day_name": f"{panel_weekday(day)} {panel_jalali(day)}",
                "day_links": _day_links(day),
            }
        return render(
            request,
            "admin/orders/reconciliation.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.opts,
                "title": _("مقایسه‌ی یک روز با حساب بانکی"),
                "form": form,
                # An order opened from this day leads back to this day.
                "here": page_address(request),
                **report,
            },
            status=400 if form.errors else 200,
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
            if request.user.has_perm("payments.view_refund"):
                sent = list(
                    Refund.objects.filter(
                        order_item__order=obj, status=Refund.Status.EXECUTED
                    ).select_related("executed_by")
                )
                # One control for a transfer, after the last product it paid back.
                context["refund_history"] = [
                    (
                        row,
                        (
                            panel_steps.return_transfer_action(
                                obj.pk, row.pk, read_return_to(request)
                            )
                            if request.user.is_superuser and sent_together(row, sent)[-1] == row
                            else None
                        ),
                    )
                    for row in sent
                ]
                context["returned_transfers"] = _returned(obj).select_related(
                    "refund", "executed_by", "created_by"
                )
            context["can_record_payment"] = self.can_record_payment(request) and can_pay_order(obj)
            if request.user.has_perm("payments.view_payment"):
                context["payment_history"] = obj.payments.select_related("matched_by", "undone_by")
            verified = obj.payments.filter(
                method=Payment.Method.MANUAL, status=Payment.Status.VERIFIED
            ).first()
            # Offered even where it is too late, since its page says why.
            if request.user.is_superuser and verified is not None:
                context["undo_action"] = panel_steps.undo_payment_action(
                    obj.pk, verified.pk, read_return_to(request)
                )
        return super().render_change_form(request, context, add, change, form_url, obj)


def _box_of(error: ValidationError) -> str | None:
    """The box a refusal of the service is about, so that box says it itself."""
    return {
        "amount_mismatch": "amount",
        "before_debt": "bank_time",
        "before_order": "bank_time",
        "returned_on": "returned_on",
    }.get(getattr(error, "code", None) or "")


def _returned(order: Order) -> QuerySet[ReturnedTransfer]:
    return ReturnedTransfer.objects.filter(refund__order_item__order=order)


def _told(request: HttpRequest, cautions: dict[str, Any]) -> bool:
    """Whether the page this form came from had already said all of these. Each is named by the
    value it is about, so a value changed since is asked about again."""
    return cautions.keys() <= set(request.POST.getlist("told"))


def _day_links(day: date) -> list[dict[str, Any]]:
    """The days beside the chosen one, so that yesterday is a press and not a date to type."""
    today = timezone.localdate()
    days = [(_("روز قبل"), day - timedelta(days=1))]
    if day != today:
        days.append((_("امروز"), today))
    if day < today:
        days.append((_("روز بعد"), day + timedelta(days=1)))
    return [
        {"label": label, "url": f"?{urlencode({'day': input_jalali(other)})}"}
        for label, other in days
    ]


def _can_open_orders(user: Any) -> bool:
    return bool(user.has_perm("orders.view_order") or user.has_perm("orders.change_order"))


def _order_link(payment: Payment, back: str = "") -> str:
    url = reverse("admin:orders_order_change", args=[payment.order_id])
    return format_html(
        '<a class="order-number" href="{}">{}</a>',
        with_return_to(url, back),
        to_panel_digits(payment.order.order_number),
    )


def _customer_link(payment: Payment, back: str = "") -> str:
    url = reverse("admin:accounts_user_change", args=[payment.order.user_id])
    who = panel_name(payment.order.user)
    return format_html('<a href="{}"><bdi dir="ltr">{}</bdi></a>', with_return_to(url, back), who)


@admin.register(Payment)
class PaymentAdmin(MissingRecordMixin, ListPageMixin):
    """Read-only, permission-scoped lookup of recorded payments."""

    list_filter = ("status", "method")
    empty_text = _(
        "همه‌ی پرداخت‌ها با شماره‌ی پیگیری بانک اینجا ثبت می‌شود. پرداخت خارج از "
        "درگاه را در صفحه‌ی همان سفارش ثبت کنید."
    )
    search_fields = ("bank_ref",)
    search_help_text = _("شماره‌ی پیگیری، سفارش یا مبلغ")
    list_select_related = ("order", "order__user", "matched_by", "undone_by")
    ordering = ("-created_at", "-pk")
    actions = None
    palette_private = True

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Payment | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Payment | None = None) -> bool:
        return False

    def get_list_display(self, request: HttpRequest) -> tuple[Any, ...]:
        # An order or a customer opened from here leads back to this search, filter and page.
        back = page_address(request)

        @admin.display(description=_("سفارش"), ordering="order__order_number")
        def order_linked(obj: Payment) -> str:
            return _order_link(obj, back)

        @admin.display(description=_("مشتری"), ordering="order__user__phone")
        def customer_linked(obj: Payment) -> str:
            return _customer_link(obj, back)

        columns: list[Any] = [
            order_linked if _can_open_orders(request.user) else "order_plain",
        ]
        if request.user.has_perm("accounts.view_user"):
            columns.append(customer_linked)
        columns.extend(["amount_shown", "method", "status_pill", "bank_ref_shown", "recorded_at"])
        return tuple(columns)

    def get_list_display_links(self, request: HttpRequest, list_display: Any) -> list[str] | None:
        return None

    def render_change_form(
        self, request: HttpRequest, context: dict[str, Any], *args: Any, **kwargs: Any
    ) -> HttpResponse:
        """A payment is only read, on a page with a name of its own: the model has its order's."""
        payment: Payment = context["original"]
        name = gettext("پرداخت سفارش %(number)s") % {
            "number": to_panel_digits(payment.order.order_number)
        }
        request.panel_page_name = name  # type: ignore[attr-defined]
        context.update(title=name, subtitle=None)
        back = page_address(request)
        if _can_open_orders(request.user):
            url = reverse("admin:orders_order_change", args=[payment.order_id])
            context["order_href"] = with_return_to(url, back)
        if request.user.has_perm("accounts.view_user"):
            url = reverse("admin:accounts_user_change", args=[payment.order.user_id])
            context["account_href"] = with_return_to(url, back)
        return cast(HttpResponse, super().render_change_form(request, context, *args, **kwargs))

    @admin.display(description=_("سفارش"), ordering="order__order_number")
    def order_plain(self, obj: Payment) -> str:
        return format_html(
            '<span class="order-number">{}</span>',
            to_panel_digits(obj.order.order_number),
        )

    @admin.display(description=_("مبلغ"), ordering="amount")
    def amount_shown(self, obj: Payment) -> str:
        return panel_toman(obj.amount)

    @admin.display(description=_("وضعیت"), ordering="status")
    def status_pill(self, obj: Payment) -> str:
        return format_html(
            '<span class="panel-pill" data-tone="{}">{}</span>',
            payment_tone(obj),
            obj.get_status_display(),
        )

    @admin.display(description=_("شماره‌ی پیگیری بانک"), ordering="bank_ref")
    def bank_ref_shown(self, obj: Payment) -> str:
        if not obj.bank_ref:
            return NOTHING
        return format_html('<bdi class="order-bank-reference" dir="ltr">{}</bdi>', obj.bank_ref)

    @admin.display(description=_("زمان ثبت"), ordering="created_at")
    def recorded_at(self, obj: Payment) -> str:
        return panel_moment(obj.created_at)

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[Payment], search_term: str
    ) -> tuple[QuerySet[Payment], bool]:
        raw = (search_term or "").strip()[:120]
        if not raw:
            return queryset, False
        latin = to_latin_digits(raw)
        cond = reference_search(raw)

        order_digits = re.sub(r"^(?:#|سفارش\s*)+", "", latin).strip()
        if order_digits.isascii() and order_digits.isdigit() and len(order_digits) <= 18:
            number = int(order_digits)
            if number <= 9_223_372_036_854_775_807:
                cond |= Q(order__order_number=number)

        amount_digits = re.sub(r"[,٬\s]", "", latin)
        if amount_digits.isascii() and amount_digits.isdigit() and 1 <= len(amount_digits) <= 12:
            amount_val = Decimal(amount_digits)
            if amount_val > 0:
                cond |= Q(amount=amount_val)

        if request.user.has_perm("accounts.view_user"):
            phone_term = phone_search_term(latin)
            if phone_term:
                cond |= Q(order__user__phone__icontains=phone_term)
            cond |= Q(order__user__email__icontains=raw) | Q(order__placement_email__icontains=raw)
            handle = raw.lstrip("@").strip()
            if handle:
                cond |= Q(order__user__telegram_username__icontains=handle)
            if latin.isascii() and latin.isdigit() and len(latin) <= 18:
                cond |= Q(order__user__telegram_id=int(latin))

        return queryset.filter(cond), False

    def palette_search_result(
        self, request: HttpRequest, obj: Payment, default_description: str
    ) -> PanelSearchResult:
        ref = obj.bank_ref or f"#{to_panel_digits(obj.order.order_number)}"
        title = panel_join((ref, panel_toman(obj.amount)))
        if _can_open_orders(request.user):
            link = reverse("admin:orders_order_change", args=[obj.order_id])
        else:
            link = reverse("admin:payments_payment_change", args=[obj.pk])
        return PanelSearchResult(
            title=title,
            description=default_description,
            link=link,
            icon="payments",
            is_private=True,
        )
