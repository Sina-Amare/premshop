import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast

import jdatetime
from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.accounts.forms import EmailField
from apps.accounts.models import User
from apps.accounts.otp import GMAIL_ERROR, normalize_gmail
from apps.catalog.inputs import normalize_customer_input
from apps.core.formatting import panel_jalali, panel_toman, to_latin_digits, to_panel_digits
from apps.orders.clock import TEHRAN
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


class JalaliDateField(forms.Field):
    def to_python(self, value: Any) -> date | None:
        if value in self.empty_values:
            return None
        text = to_latin_digits(str(value).strip())
        found = re.fullmatch(r"(\d{4})/(\d{1,2})/(\d{1,2})", text)
        try:
            if found is None:
                raise ValueError
            return jdatetime.date(*map(int, found.groups())).togregorian()
        except ValueError, OverflowError:
            raise ValidationError(
                _("تاریخ را به شکل سال/ماه/روز بنویسید، مثل ۱۴۰۵/۰۹/۱۵.")
            ) from None


class ReconciliationForm(forms.Form):
    day = JalaliDateField(
        label=_("روز (شمسی)"),
        widget=forms.TextInput(attrs={"dir": "ltr", "inputmode": "numeric", "data-format": "date"}),
    )


class RefundTransferForm(ManualPaymentForm):
    refund_ids = forms.TypedMultipleChoiceField(
        label=_("بازپرداخت‌های این واریز"),
        coerce=int,
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": _("دست‌کم یک بازپرداخت را انتخاب کنید.")},
    )
    destination_kind = forms.ChoiceField(label=_("نوع مقصد"), choices=Refund.Destination.choices)
    destination_last4 = forms.RegexField(
        label=_("چهار رقم آخر مقصد"),
        regex=r"^\d{4}$",
        max_length=4,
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
    bank_date = JalaliDateField(
        label=_("تاریخ واریز (شمسی)"),
        widget=forms.TextInput(attrs={"dir": "ltr", "inputmode": "numeric", "data-format": "date"}),
    )
    bank_time = forms.TimeField(
        label=_("ساعت واریز (تهران، با ثانیه)"),
        input_formats=["%H:%M:%S"],
        widget=forms.TextInput(attrs={"dir": "ltr", "inputmode": "numeric", "data-format": "time"}),
    )
    field_order = [
        "refund_ids",
        "amount",
        "destination_kind",
        "destination_last4",
        "bank_ref",
        "bank_date",
        "bank_time",
    ]

    def __init__(self, *args: Any, refunds: list[Refund], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["amount"].label = _("مبلغ واریزشده (تومان)")
        self.fields["amount"].help_text = _("برابر جمع بازپرداخت‌های انتخاب‌شده")
        # Each item by its place in its order, never its database id.
        places = item_numbers({row.order_item.order_id for row in refunds})
        cast(forms.TypedMultipleChoiceField, self.fields["refund_ids"]).choices = [
            (
                row.pk,
                _("محصول %(item)s · %(amount)s · %(status)s")
                % {
                    "item": f"{to_panel_digits(places[row.order_item_id])} · \u2068{row.order_item.product_snapshot.get('name', '')}\u2069، \u2068{row.order_item.product_snapshot.get('plan_title', '')}\u2069",
                    "amount": panel_toman(row.amount),
                    "status": row.get_status_display(),
                },
            )
            for row in refunds
            if self.is_bound or row.status == Refund.Status.OWED
        ]
        if len(self.fields["refund_ids"].choices) == 1:  # type: ignore[attr-defined]
            # One transfer to record needs no choosing; the amount is still typed as a check.
            self.initial["refund_ids"] = [self.fields["refund_ids"].choices[0][0]]  # type: ignore[attr-defined]
        now = timezone.localtime(timezone.now(), TEHRAN)
        self.initial.update(
            bank_date=panel_jalali(now, with_month_name=False), bank_time=now.strftime("%H:%M:%S")
        )

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if not self.errors:
            data["executed_at"] = datetime.combine(data["bank_date"], data["bank_time"], TEHRAN)
        return data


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
            "رسید، خبرهای این سفارش و کد نمایش اطلاعات تحویل به همین ایمیل می‌رسد. "
            "اگر در حساب کاربری ایمیلی ثبت نکرده‌اید، همین ایمیل در حسابتان هم ثبت می‌شود."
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
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        if account is not None and checkout_email_required(account):
            email = self.fields["email"]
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
                self.fields[name] = forms.CharField(
                    label=line.plan.activation_input_label,
                    help_text=(
                        f"امکان تغییر {kind} پس از ثبت سفارش وجود ندارد. "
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
