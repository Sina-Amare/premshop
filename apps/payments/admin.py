import re
from collections.abc import Callable, Collection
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
from django.forms import Form
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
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
from apps.core.admin_return import MissingRecordMixin, place_name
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
    MistakenMoneyForm,
    OrderNumberForm,
    ReconciliationForm,
    RefundTransferForm,
    ReturnedTransferForm,
    ReturnMoneyForm,
    UnmatchedMoneyForm,
)
from apps.payments.models import Payment, Refund, ReturnedTransfer, UnmatchedMoney
from apps.payments.selectors import (
    came_in_with,
    listed_with,
    orders_of,
    reconciliation,
    reference_key,
    reference_matches,
    reference_search,
    sent_together,
)
from apps.payments.services import (
    MONEY_CLOSED,
    PAYMENT_UNDONE,
    TRANSFER_RETURNED,
    drop_unmatched_money,
    execute_refunds,
    list_unmatched_money,
    record_manual_payment,
    return_transfer,
    return_unmatched_money,
    sent_early,
    undo_payment,
    use_unmatched_money,
)

# The closed rows shown under the open ones.
CLOSED_MONEY_ROWS = 50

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
                "unmatched/",
                self.admin_site.admin_view(self.unmatched_view),
                name="orders_order_unmatched",
            ),
            path(
                "unmatched/<int:money_id>/",
                self.admin_site.admin_view(self.close_unmatched_view),
                name="orders_order_close_unmatched",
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
        if request.method == "GET":
            # Said before a form is filled in for nothing.
            if refusal is not None:
                self._say_it_is_unmatched(request, order, refusal)
                return self._to_order(request, order.pk)
            return self._order_page(request, order, opened="payment")
        form = ManualPaymentForm(request.POST)
        cautions: dict[str, Any] = {}
        if form.is_valid():
            typed = form.cleaned_data["bank_ref"]
            cautions = self.reference_caution(request, typed, order.pk)
            for row in listed_with(typed):
                if row.status == UnmatchedMoney.Status.RETURNED and not _surplus_of(row, order):
                    cautions[f"sent back {row.pk}"] = _(
                        "پولی با همین شماره‌ی پیگیری در فهرست پول‌های بلاتکلیف بود و در %(day)s به"
                        " فرستنده‌اش برگردانده شده است."
                    ) % {"day": panel_jalali(cast(date, row.returned_on))}
            short = supply.short_since_released(order, self._units(order) if not refusal else [])
            record = partial(
                record_manual_payment,
                order_id=order.pk,
                actor=cast(User, request.user),
                amount=form.cleaned_data["amount"],
                bank_ref=form.cleaned_data["bank_ref"],
            )
            if _recorded(request, form, cautions, record):
                self.message_user(request, _("پرداخت ثبت شد."), messages.SUCCESS)
                # Said again: the form may have been open since before the units were given back.
                for note in short:
                    self.message_user(request, note, messages.WARNING)
                self._say_it_is_still_listed(request, order, form.cleaned_data["bank_ref"])
                return self._to_order(request, order.pk)
        return self._order_page(
            request,
            self._read_again(request, order.pk),
            status=400,
            opened="payment",
            payment_form=form,
            cautions=cautions,
        )

    @staticmethod
    def _units(order: Order) -> list[OrderItem]:
        return list(order.items.select_related("plan__product").defer("customer_input"))

    def _say_it_is_unmatched(self, request: HttpRequest, order: Order, refusal: Any) -> None:
        """Money for an order that takes none is the shop's debt, and has a list of its own."""
        here = panel_steps.order_url(order.pk, read_return_to(request))
        page = with_return_to(
            f"{reverse('admin:orders_order_unmatched')}?order={order.order_number}", here
        )
        self.message_user(
            request,
            format_html(
                '{} {} <a href="{}#unmatched-add-title">{}</a>',
                refusal,
                _("اگر پولی برای این سفارش به حساب رسیده است، آن را در پول‌های بلاتکلیف ثبت کنید."),
                page,
                _("ثبت پول بلاتکلیف"),
            ),
            messages.WARNING,
        )

    def can_pay(self, request: HttpRequest, order: Order) -> bool:
        # Asked of the database only where the products leave it open.
        waiting = {OrderItem.Status.PENDING_PAYMENT, OrderItem.Status.CANCELLED}
        return (
            self.can_record_payment(request)
            and {item.status for item in order.items.all()} <= waiting
            and can_pay_order(order)
        )

    def _payment_part(
        self, request: HttpRequest, order: Order, form: ManualPaymentForm | None, cautions: Any
    ) -> dict[str, Any]:
        """The form a payment is recorded with, and what to know before its money is taken."""
        units = self._units(order)
        late = order.cancelled_at is not None
        return {
            "payment_form": form or ManualPaymentForm(),
            "cautions": cautions,
            "late": late,
            "by_customer": any(
                unit.cancel_reason == OrderItem.CancelReason.CUSTOMER_BEFORE_PAYMENT
                for unit in units
            ),
            "moved": [
                *(self._newer_order(request, order) if late else []),
                *supply.short_since_released(order, units),
                *(supply.old_terms(order, units) if late else []),
                *supply.moved_since_ordered(units),
            ],
        }

    def _money_parts(
        self,
        request: HttpRequest,
        order: Order,
        job: panel_steps.Job | None,
        *,
        can_pay: bool,
        typed: dict[str, Any],
    ) -> dict[str, Any]:
        back, user = read_return_to(request), cast(User, request.user)
        parts: dict[str, Any] = {"can_record_payment": can_pay}
        kind = job.kind if job is not None else ""
        payment_form, refund_form = typed.get("payment_form"), typed.get("refund_form")
        if can_pay:
            parts["payment_href"] = with_return_to(
                reverse("admin:orders_order_record_manual_payment", args=[order.pk]), back
            )
            # A closed order takes money that came late, and only when its page is asked for it.
            if kind == "unpaid" or typed.get("opened") == "payment":
                parts |= self._payment_part(
                    request, order, payment_form, typed.get("cautions") or {}
                )
        elif payment_form is not None:
            parts["money_error"] = _all_errors(payment_form)
        if job is not None and kind == "refund" and self.can_execute_refunds(request):
            parts["refund_form"] = refund_form or RefundTransferForm(
                refunds=[line.item.refund for line in job.lines]
            )
            parts["cautions"] = typed.get("cautions") or {}
        elif refund_form is not None:
            parts["money_error"] = _all_errors(refund_form)
        if user.has_perm("payments.view_refund"):
            sent = list(
                Refund.objects.filter(
                    order_item__order=order, status=Refund.Status.EXECUTED
                ).select_related("executed_by")
            )
            # One control for a transfer, after the last product it paid back.
            parts["refund_history"] = [
                (
                    row,
                    (
                        panel_steps.return_transfer_action(order.pk, row.pk, back)
                        if user.is_superuser and sent_together(row, sent)[-1] == row
                        else None
                    ),
                )
                for row in sent
            ]
            parts["returned_transfers"] = _returned(order).select_related(
                "refund", "executed_by", "created_by"
            )
        if user.has_perm("payments.view_payment"):
            payments = list(order.payments.select_related("matched_by", "undone_by"))
            parts["payment_history"] = payments
            parts["unmatched_money"] = (
                UnmatchedMoney.objects.exclude(status=UnmatchedMoney.Status.MISTAKE)
                .filter(Q(order=order) | Q(payment__order=order))
                .select_related("created_by", "payment")
            )
            parts["closes_money"] = self.can_record_payment(request)
            verified = next(
                (
                    row
                    for row in payments
                    if row.method == Payment.Method.MANUAL and row.status == Payment.Status.VERIFIED
                ),
                None,
            )
            # Drawn only while it can be done. Its own page says why when it is too late.
            if (
                user.is_superuser
                and verified is not None
                and not undo_payment_refusal(order.items.all())
            ):
                parts["undo_action"] = panel_steps.undo_payment_action(order.pk, verified.pk, back)
        return parts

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
            else _("سفارش از لحظه‌ی لغو تا ۲۴ ساعت در انتظار پرداخت می‌ماند.")
        )
        effects: list[object] = [after, told]
        done: list[object] = [
            _(
                "ثبت پرداخت لغو شد. اگر پول به حساب رسیده است، آن را برای سفارش خودش یا در پول‌های"
                " بلاتکلیف ثبت کنید."
            )
        ]
        # What this payment took from the list goes back to it; only the rest is still to record.
        if listed := sum(payment.unmatched_money.values_list("amount", flat=True)):
            total = {"total": panel_toman(listed)}
            effects.insert(
                1,
                _("%(total)s پول بلاتکلیف که در این پرداخت حساب شده است، دوباره باز می‌شود.")
                % total,
            )
            done = [
                _("ثبت پرداخت لغو شد. %(total)s پول بلاتکلیف که در آن حساب شده بود، دوباره باز شد.")
                % total
            ]
            if listed < payment.amount:
                done.append(
                    _(
                        "اگر بقیه‌ی پول هم به حساب رسیده است، آن را برای سفارش خودش یا در پول‌های"
                        " بلاتکلیف ثبت کنید."
                    )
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
            effects=" ".join(map(str, effects)),
            done=format_html(
                '{} <a href="{}">{}</a>',
                " ".join(map(str, done)),
                with_return_to(
                    reverse("admin:orders_order_unmatched"),
                    panel_steps.order_url(order.pk, read_return_to(request)),
                ),
                _("مشاهده‌ی پول‌های بلاتکلیف"),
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
        owed = next((row for row in refunds if row.status == Refund.Status.OWED), None)
        if request.method == "GET":
            if owed is None:
                self.message_user(request, _("بازپرداختی در انتظار واریز نیست."), messages.INFO)
                return self._to_order(request, order.pk)
            return self._order_page(request, order, item_id=owed.order_item_id)
        form = RefundTransferForm(request.POST, refunds=refunds)
        cautions: dict[str, Any] = {}
        early = None
        if form.is_valid():
            typed = form.cleaned_data["bank_ref"]
            cautions = self.reference_caution(request, typed, order.pk)
            if came_in := _number_of_money_in(typed):
                # One question, that also names the order whose money it is.
                elsewhere = self.reference_elsewhere(request, typed, order.pk)
                cautions = {key: f"{said} {elsewhere}".strip() for key, said in came_in.items()}
            sent = form.cleaned_data["executed_at"]
            chosen = [row for row in refunds if row.pk in form.cleaned_data["refund_ids"]]
            typed = reference_key(typed)
            if any(reference_key(row.bank_ref) == typed for row in _returned(order)):
                cautions[f"returned {typed}"] = _(
                    "بانک واریزی را که همین شماره‌ی پیگیری را داشت به حساب فروشگاه برگردانده است."
                )
            if early := sent_early(chosen, sent):
                cautions[f"sent {sent.isoformat()}"] = early
            record = partial(
                execute_refunds,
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
            if _recorded(request, form, cautions, record):
                self.message_user(request, _("واریز بازپرداخت ثبت شد."), messages.SUCCESS)
                return self._to_order(request, order.pk)
        return self._order_page(
            request,
            self._read_again(request, order.pk),
            item_id=owed.order_item_id if owed is not None else None,
            status=400,
            refund_form=form,
            cautions=cautions,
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
            record = partial(
                return_transfer, refund_id=refund.pk, actor=request.user, **form.cleaned_data
            )
            if _recorded(request, form, {}, record):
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

    def _say_it_is_still_listed(self, request: HttpRequest, order: Order, reference: str) -> None:
        """This payment may be money of the list, which would then be counted twice."""
        for row in listed_with(reference):
            if row.status == UnmatchedMoney.Status.OPEN and not _surplus_of(row, order):
                url = reverse("admin:orders_order_close_unmatched", args=[row.pk])
                self.message_user(
                    request,
                    format_html(
                        '{} <a href="{}?as=used&amp;order={}">{}</a>',
                        _(
                            "همین شماره‌ی پیگیری در پول‌های بلاتکلیف هم باز است. اگر همان پول است،"
                            " بنویسید که برای این سفارش بوده است."
                        ),
                        url,
                        order.order_number,
                        _("تعیین تکلیف پول"),
                    ),
                    messages.WARNING,
                )

    @method_decorator(sensitive_post_parameters())
    @method_decorator(sensitive_variables())
    def unmatched_view(self, request: HttpRequest) -> HttpResponse:
        """Money in the account that is no order's payment: what is open, and the form for more."""
        if not self.can_record_payment(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        viewable = partial(self.viewable_orders, request)
        form = UnmatchedMoneyForm(
            request.POST if request.method == "POST" else None,
            viewable=viewable,
            initial={"arrived_on": request.GET.get("day"), "order": request.GET.get("order")},
        )
        cautions: dict[str, Any] = {}
        if form.is_bound and form.is_valid():
            facts = dict(form.cleaned_data)
            order = facts.pop("order")
            cautions = self._money_cautions(request, facts["bank_ref"], order)
            record = partial(
                list_unmatched_money,
                actor=cast(User, request.user),
                order_id=order.pk if order else None,
                **facts,
            )
            if _recorded(request, form, cautions, record):
                self.message_user(request, _("پول در فهرست ثبت شد."), messages.SUCCESS)
                return redirect(with_return_to(request.path, read_return_to(request)))
        rows = UnmatchedMoney.objects.select_related(
            "order", "payment__order", "created_by", "closed_by"
        )
        waiting = list(rows.filter(status=UnmatchedMoney.Status.OPEN))
        closed = list(
            rows.exclude(status=UnmatchedMoney.Status.OPEN).order_by("-closed_at", "-pk")[
                :CLOSED_MONEY_ROWS
            ]
        )
        return render(
            request,
            "admin/orders/unmatched.html",
            {
                **self.admin_site.each_context(request),
                **self._money_way_back(request, "report"),
                "opts": self.opts,
                "title": _("پول‌های بلاتکلیف"),
                "form": form,
                "cautions": cautions,
                "waiting": [{"money": row} for row in waiting],
                "waiting_total": sum(row.amount for row in waiting),
                "closed": [{"money": row} for row in closed],
                "row_limit": CLOSED_MONEY_ROWS,
                "money_orders": viewable(orders_of([*waiting, *closed])),
                "closes_money": True,
                "here": page_address(request),
            },
            status=400 if form.is_bound else 200,
        )

    def _money_cautions(
        self, request: HttpRequest, reference: str, order: Order | None
    ) -> dict[str, Any]:
        key, cautions = reference_key(reference), {}
        if rows := listed_with(reference):
            cautions[f"listed {key}"] = gettext(
                "این شماره‌ی پیگیری در همین فهرست برای %(amounts)s هم ثبت شده است."
            ) % {"amounts": panel_join([panel_toman(row.amount) for row in rows])}
        # The order it came with has this reference by right: one transfer, more than its total.
        elsewhere = self.reference_elsewhere(request, reference, order.pk if order else 0)
        if elsewhere:
            advice = (
                ""
                if order
                else gettext("اگر اضافه‌ی همان واریز است، شماره‌ی آن سفارش را هم بنویسید.")
            )
            cautions[f"reference {key}"] = f"{elsewhere} {advice}".strip()
        return cautions

    def _money_way_back(self, request: HttpRequest, page: str) -> dict[str, Any]:
        """Back to where the operator came from, or to the page this one hangs off."""
        back = read_return_to(request)
        address = back or reverse(f"admin:orders_order_{page}")
        return {"return_to": back, "back_href": address, "back_label": place_name(address)}

    @method_decorator(sensitive_post_parameters())
    @method_decorator(sensitive_variables())
    def close_unmatched_view(self, request: HttpRequest, money_id: int) -> HttpResponse:
        """What became of one row: used for an order, sent back, or entered by mistake."""
        if not self.can_record_payment(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        money = get_object_or_404(
            UnmatchedMoney.objects.select_related(
                "order", "payment__order", "created_by", "closed_by"
            ),
            pk=money_id,
        )
        actor = cast(User, request.user)
        viewable = partial(self.viewable_orders, request)
        way = request.GET.get("as") or ("returned" if money.order_id else "used")
        data = request.POST if request.method == "POST" else None
        cautions: dict[str, Any] = {}
        form: Form
        if way == "used":
            typed = request.GET.get("order") or (money.order and money.order.order_number)
            form = OrderNumberForm(data, viewable=viewable, initial={"order": typed})
        elif way == "returned":
            form = ReturnMoneyForm(data)
        elif way == "mistake":
            if not request.user.is_superuser:
                raise PermissionDenied
            form = MistakenMoneyForm(data)
        else:
            raise Http404
        if form.is_bound and form.is_valid():
            facts = form.cleaned_data
            record: Callable[[], Any]
            if way == "used":
                cautions = _not_the_same_payment(request, money, facts["order"])
                record = partial(
                    use_unmatched_money,
                    money_id=money.pk,
                    actor=actor,
                    order_id=facts["order"].pk,
                )
            elif way == "returned":
                cautions = _number_of_money_in(facts["bank_ref"])
                record = partial(return_unmatched_money, money_id=money.pk, actor=actor, **facts)
            else:
                record = partial(
                    drop_unmatched_money, money_id=money.pk, actor=actor, reason=facts["note"]
                )
            if _recorded(request, form, cautions, record):
                self.message_user(request, _("تکلیف این پول مشخص شد."), messages.SUCCESS)
                return redirect(read_return_to(request) or reverse("admin:orders_order_unmatched"))
        ways = [("used", _("برای سفارش بود")), ("returned", _("برگرداندیم"))]
        if request.user.is_superuser:
            ways.append(("mistake", _("ثبت اشتباه بود")))
        return render(
            request,
            "admin/orders/close_unmatched.html",
            {
                **self.admin_site.each_context(request),
                **self._money_way_back(request, "unmatched"),
                "opts": self.opts,
                "title": _("تعیین تکلیف پول"),
                "money": money,
                "money_orders": viewable(orders_of([money])),
                "way": way,
                "ways": [
                    (
                        key,
                        label,
                        with_return_to(f"{request.path}?as={key}", read_return_to(request)),
                    )
                    for key, label in ways
                ],
                "form": form,
                "cautions": cautions,
                "closed": "" if money.status == UnmatchedMoney.Status.OPEN else MONEY_CLOSED,
                "here": page_address(request),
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
                "closes_money": self.can_record_payment(request),
                **report,
            },
            status=400 if form.errors else 200,
        )


def _all_errors(form: Form) -> str:
    """What the order page says at its top when it no longer draws the form that was sent."""
    return " ".join(str(said) for said in dict.fromkeys(sum(form.errors.values(), [])))


def _box_of(error: ValidationError) -> str | None:
    """The box a refusal of the service is about, so that box says it itself."""
    code = getattr(error, "code", None) or ""
    if code in ("amount", "arrived_on", "order", "note", "returned_on"):
        return code
    return {
        "amount_mismatch": "amount",
        "before_debt": "bank_time",
        "before_order": "bank_time",
    }.get(code)


def _not_the_same_payment(
    request: HttpRequest, money: UnmatchedMoney, order: Order
) -> dict[str, Any]:
    """The payment this money is said to be, when it does not look like it: money that came beyond
    the total, or a second time, is owed back and is no part of that payment."""
    paid = order.payments.filter(status=Payment.Status.VERIFIED).first()
    if paid is None or (
        paid.amount == money.amount
        and reference_key(paid.bank_ref) == reference_key(money.bank_ref)
    ):
        return {}
    if not request.user.has_perm("payments.view_payment"):
        hidden = _(
            "پرداخت این سفارش با مبلغ یا شماره‌ی پیگیری دیگری ثبت شده است. اگر مشتری این پول را"
            " اضافه یا دوباره فرستاده است، باید آن را برگردانید."
        )
        return {f"payment {paid.pk}": hidden}
    facts = {"amount": panel_toman(paid.amount), "reference": f"\u2066{paid.bank_ref}\u2069"}
    said = _(
        "پرداخت این سفارش %(amount)s با شماره‌ی پیگیری %(reference)s ثبت شده است. اگر مشتری این پول"
        " را اضافه یا دوباره فرستاده است، باید آن را برگردانید."
    )
    return {f"payment {paid.pk}": said % facts}


def _number_of_money_in(reference: str) -> dict[str, Any]:
    """Of money the shop sent, the receipt has a number of its own."""
    if not came_in_with(reference):
        return {}
    said = _("این شماره‌ی پیگیری پولی است که به حساب فروشگاه رسیده، نه پولی که شما واریز کرده‌اید.")
    return {f"arrived {reference_key(reference)}": said}


def _returned(order: Order) -> QuerySet[ReturnedTransfer]:
    return ReturnedTransfer.objects.filter(refund__order_item__order=order)


def _surplus_of(money: UnmatchedMoney, order: Order) -> bool:
    """What came beyond the order's total: on the list by right, and no part of its payment."""
    return money.order_id == order.pk and money.amount != order.total_amount


def _recorded(
    request: HttpRequest, form: Form, cautions: dict[str, Any], record: Callable[[], Any]
) -> bool:
    """Records it once the page this form came from has said every caution. Before that it is only
    a trial, since what is wrong is said before what is merely unusual. Each caution is named by
    the value it is about, so a value changed since is asked about again."""
    told = cautions.keys() <= set(request.POST.getlist("told"))
    try:
        with transaction.atomic():
            record()
            if not told:
                transaction.set_rollback(True)
    except ValidationError as error:
        form.add_error(_box_of(error), error)
        cautions.clear()
        return False
    return told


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
