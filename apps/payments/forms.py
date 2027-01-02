import re
from collections.abc import Callable, Collection
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.accounts.forms import EmailField
from apps.accounts.models import User
from apps.accounts.otp import GMAIL_ERROR, normalize_gmail
from apps.catalog.inputs import normalize_customer_input
from apps.core.formatting import panel_toman, to_latin_digits, to_panel_digits
from apps.core.panel_dates import PanelDateField, PanelTimeField
from apps.orders.clock import TEHRAN
from apps.orders.models import Order
from apps.orders.selectors import item_numbers
from apps.orders.services import CHECKOUT_EMAIL_REQUIRED, Purchase, checkout_email_required
from apps.payments.models import Refund


class GroupedTomanField(forms.DecimalField):
    def to_python(self, value: Any) -> Any:
        # The page prints totals grouped (۳۹۹,۹۰۰); the service still demands an exact match.
        if isinstance(value, str):
            value = re.sub(r"[,،٬\s]", "", value)
        return super().to_python(value)


class ManualPaymentForm(forms.Form):
    amount = GroupedTomanField(
        label=_("مبلغ دریافتی (تومان)"),
        max_digits=12,
        decimal_places=0,
        min_value=Decimal(1),
        help_text=_(
            "اگر بیشتر از جمع سفارش رسیده است، اضافه‌اش را در پول‌های بلاتکلیف ثبت کنید. اگر کمتر رسیده"
            " است، همان مبلغ را با شماره‌ی این سفارش آنجا ثبت کنید. وقتی بقیه‌اش رسید، پرداخت کامل را"
            " اینجا ثبت کنید و بعد در تعیین تکلیف آن پول، «برای سفارش بود» را انتخاب کنید."
        ),
        error_messages={"min_value": _("عددی بزرگ‌تر از صفر وارد کنید.")},
        widget=forms.TextInput(
            attrs={"inputmode": "numeric", "dir": "ltr", "data-format": "amount", "data-money": ""}
        ),
    )
    bank_ref = forms.CharField(
        label=_("شماره‌ی پیگیری بانک"),
        max_length=64,
        widget=forms.TextInput(attrs={"dir": "ltr", "autocomplete": "off"}),
    )


class LastFourField(forms.RegexField):
    """Four digits, or a whole card or Sheba number, whose last four are kept."""

    def to_python(self, value: Any) -> Any:
        number = re.sub(
            r"[\s-]|^\s*IR", "", to_latin_digits(super().to_python(value) or ""), flags=re.I
        )
        return number[-4:] if re.fullmatch(r"\d{16}|\d{24}", number) else number


class ReconciliationForm(forms.Form):
    day = PanelDateField(gregorian=False, label=_("روز (شمسی)"))


class ReturnedTransferForm(forms.Form):
    expected_event_id = forms.IntegerField(widget=forms.HiddenInput)
    returned_on = PanelDateField(
        gregorian=False,
        label=_("تاریخ برگشت پول (شمسی)"),
        help_text=_("روزی که در گردش حساب بانکی کنار این پول نوشته شده است."),
    )


class DestinationForm(forms.Form):
    destination_kind = forms.ChoiceField(label=_("نوع مقصد"), choices=Refund.Destination.choices)
    destination_last4 = LastFourField(
        label=_("چهار رقم آخر مقصد"),
        regex=r"^\d{4}$",
        error_messages={"invalid": _("چهار رقم آخر کارت یا شبا را وارد کنید.")},
        widget=forms.TextInput(
            attrs={
                "dir": "ltr",
                "inputmode": "numeric",
                "autocomplete": "off",
                "data-format": "digits",
            }
        ),
    )


class RefundTransferForm(DestinationForm, ManualPaymentForm):
    refund_ids = forms.TypedMultipleChoiceField(
        label=_("کدام بازپرداخت‌ها را واریز کرده‌اید"),
        coerce=int,
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": _("دست‌کم یک بازپرداخت را انتخاب کنید.")},
    )
    bank_date = PanelDateField(gregorian=False, label=_("تاریخ واریز (شمسی)"))
    bank_time = PanelTimeField(
        label=_("ساعت واریز (تهران)"),
        help_text=_("اگر رسید ثانیه دارد، آن را هم بنویسید."),
        error_messages={"invalid": _("ساعت را مثل ۱۰:۰۰ یا ۱۰:۰۰:۲۵ بنویسید.")},
    )
    field_order = [
        "refund_ids",
        "amount",
        "bank_ref",
        "destination_kind",
        "destination_last4",
        "bank_date",
        "bank_time",
    ]

    def __init__(self, *args: Any, refunds: list[Refund], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["amount"].label = _("مبلغ واریزشده (تومان)")
        owed = [row for row in refunds if row.status == Refund.Status.OWED]
        # With one refund its amount is already on the page; the box stays empty, since typing it
        # is the check that the transfer was looked at.
        self.fields["amount"].help_text = (
            _("باید با جمع بازپرداخت‌های انتخاب‌شده یکی باشد: %(total)s")
            % {"total": panel_toman(owed[0].amount)}
            if len(owed) == 1
            else _("باید با جمع بازپرداخت‌های انتخاب‌شده یکی باشد")
        )
        # Each item by its place in its order, never its database id.
        places = item_numbers({row.order_item.order_id for row in refunds})
        transfers = [
            (
                row.pk,
                _("محصول %(item)s، %(amount)s، %(status)s")
                % {
                    "item": f"{to_panel_digits(places[row.order_item_id])}{_('،')} \u2068{row.order_item.product_snapshot.get('name', '')}\u2069{_('،')} \u2068{row.order_item.product_snapshot.get('plan_title', '')}\u2069",
                    "amount": panel_toman(row.amount),
                    "status": row.get_status_display(),
                },
            )
            for row in refunds
            if self.is_bound or row.status == Refund.Status.OWED
        ]
        cast(forms.TypedMultipleChoiceField, self.fields["refund_ids"]).choices = transfers
        if len(transfers) == 1:
            # One transfer to record needs no choosing; the amount is still typed as a check.
            self.initial["refund_ids"] = [transfers[0][0]]
        # The hour is on the receipt; the hour this page was opened would be recorded as if it were.
        self.initial["bank_date"] = timezone.localtime(timezone.now(), TEHRAN).date()

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if not self.errors:
            data["executed_at"] = datetime.combine(data["bank_date"], data["bank_time"], TEHRAN)
        return data


class OrderNumberForm(forms.Form):
    """Asks for an order by the number its customer knows."""

    order = forms.ModelChoiceField(
        Order.objects.all(),
        to_field_name="order_number",
        label=_("شماره‌ی سفارش"),
        error_messages={"invalid_choice": _("سفارشی با این شماره پیدا نکردیم.")},
        widget=forms.TextInput(
            attrs={
                "dir": "ltr",
                "inputmode": "numeric",
                "autocomplete": "off",
                "data-format": "digits",
            }
        ),
    )

    def __init__(
        self, *args: Any, viewable: Callable[[Collection[int]], set[int]], **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self.viewable = viewable

    def clean_order(self) -> Order | None:
        order = cast(Order | None, self.cleaned_data["order"])
        if order is not None and not self.viewable([order.pk]):
            raise ValidationError(self.fields["order"].error_messages["invalid_choice"])
        return order


class UnmatchedMoneyForm(OrderNumberForm, ManualPaymentForm):
    arrived_on = PanelDateField(
        gregorian=False,
        label=_("تاریخ رسیدن پول (شمسی)"),
        help_text=_("روزی که در گردش حساب بانکی کنار این پول نوشته شده است."),
    )
    note = forms.CharField(
        label=_("یادداشت (اختیاری)"),
        max_length=2000,
        required=False,
        help_text=_("شماره‌ی کامل کارت یا شبا را اینجا ننویسید."),
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    field_order = ["amount", "bank_ref", "arrived_on", "order", "note"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["amount"].label = _("مبلغ (تومان)")
        self.fields["amount"].help_text = _(
            "اگر مشتری بیشتر از مبلغ سفارش فرستاده است، فقط اضافه‌اش را بنویسید."
        )
        self.fields["order"].required = False
        self.fields["order"].label = _("شماره‌ی سفارش (اختیاری)")


class ReturnMoneyForm(DestinationForm):
    returned_on = PanelDateField(gregorian=False, label=_("تاریخ واریز (شمسی)"))
    bank_ref = forms.CharField(
        label=_("شماره‌ی پیگیری بانک"),
        max_length=64,
        widget=forms.TextInput(attrs={"dir": "ltr", "autocomplete": "off"}),
    )
    field_order = ["bank_ref", "destination_kind", "destination_last4", "returned_on"]


class MistakenMoneyForm(forms.Form):
    note = forms.CharField(
        label=_("دلیل"), max_length=2000, widget=forms.Textarea(attrs={"rows": 2})
    )


class CheckoutForm(forms.Form):
    quote = forms.CharField(max_length=20000, widget=forms.HiddenInput)
    checkout_id = forms.UUIDField(widget=forms.HiddenInput)
    discount_code = forms.CharField(
        label="کد تخفیف",
        max_length=32,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "field__input",
                "dir": "ltr",
                "autocomplete": "off",
                "autocapitalize": "characters",
                "data-format": "code",
            }
        ),
    )
    email = EmailField(
        label="ایمیل (اختیاری)",
        max_length=254,
        required=False,
        help_text=(
            "فقط ایمیل Gmail را می‌پذیریم. "
            "رسید، خبرهای این سفارش و کد نمایش اطلاعات تحویل به همین ایمیل می‌رسد."
        ),
        error_messages={"invalid": GMAIL_ERROR},
        widget=forms.EmailInput(
            attrs={
                "class": "field__input",
                "dir": "ltr",
                "autocomplete": "email",
                "data-format": "email",
            }
        ),
    )

    def __init__(
        self,
        *args: Any,
        purchase: Purchase | None = None,
        account: User | None = None,
        save_email: bool = False,
        renewed: Collection[int] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        email = self.fields["email"]
        if save_email:
            email.help_text += (
                " اگر در حساب کاربری ایمیلی ثبت نکرده‌اید، همین ایمیل در حسابتان هم ثبت می‌شود."
            )
        if account is not None and checkout_email_required(account):
            email.required = True
            email.label = "ایمیل"
            email.error_messages["required"] = CHECKOUT_EMAIL_REQUIRED
        self.input_fields = []
        self.input_types: dict[str, str] = {}
        if purchase:
            for line in purchase.lines:
                if line.plan.input_type == "none":
                    continue
                name = f"customer_input_{line.plan.pk}"
                self.input_types[name] = line.plan.input_type
                kind = "ایمیل" if line.plan.input_type == "email" else "نام کاربری"
                same = "همان ایمیلی" if line.plan.input_type == "email" else "همان نام کاربری‌ای"
                again = (
                    f"برای تمدید، {same} را بنویسید که اشتراکتان روی آن فعال است. "
                    if line.plan.pk in renewed
                    else ""
                )
                self.fields[name] = forms.CharField(
                    label=line.plan.activation_input_label,
                    help_text=(
                        f"{again}امکان تغییر {kind} پس از ثبت سفارش وجود ندارد. "
                        f"پیش از ثبت نهایی از درستی {kind} وارد شده اطمینان حاصل کنید."
                    ),
                    max_length=254 if line.plan.input_type == "email" else 151,
                    widget=forms.TextInput(
                        attrs={
                            "class": "field__input",
                            "dir": "ltr",
                            "autocomplete": "off",
                            "type": "email" if line.plan.input_type == "email" else "text",
                            # As on the order page; a username may hold Persian letters.
                            **({"data-format": "email"} if line.plan.input_type == "email" else {}),
                            # Set here, so Django will not add the hint's id by itself.
                            "aria-describedby": f"{name}_product id_{name}_helptext",
                        }
                    ),
                )
                self.input_fields.append((line, self[name]))

    def clean_email(self) -> str:
        return normalize_gmail(self.cleaned_data["email"])

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        for name, kind in self.input_types.items():
            if name not in cleaned:
                continue
            try:
                cleaned[name] = normalize_customer_input(kind, cleaned[name])
            except ValidationError as error:
                self.add_error(name, error)
        return cleaned
