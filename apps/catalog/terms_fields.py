"""The boxes for what a plan promises, the form of what one of its suppliers changes of that, and
the form of a supplier that has no list."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, cast
from urllib.parse import urlsplit

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import MaxLengthValidator, URLValidator
from django.utils.html import format_html
from django.utils.safestring import SafeString
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from unfold.widgets import (
    UnfoldAdminSelectWidget,
    UnfoldAdminTextareaWidget,
    UnfoldAdminTextInputWidget,
)

from apps.catalog import supplier_feed
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    Product,
    SupplierItem,
    validate_warranty,
)
from apps.catalog.supplier_watch import MAX_TOMAN, HandOffer
from apps.core.content import PLACEHOLDER
from apps.core.formatting import to_latin_digits, to_panel_digits


class OneParagraphWidget(UnfoldAdminTextareaWidget):
    """Shown to the customer as one paragraph, so its lines are joined before they are counted."""

    def value_from_datadict(self, data: Any, files: Any, name: str) -> str | None:
        value = super().value_from_datadict(data, files, name)
        return None if value is None else " ".join(value.split())


class WarrantyWidget(forms.MultiWidget):
    """The kind, and beside it the number of days, which shows only for that kind (.warranty)."""

    DAYS = "days"
    use_fieldset = False  # One label and one error stand for both boxes.

    def __init__(self, attrs: Any = None) -> None:
        # «decimal» keeps a comma or a space for the server to refuse: «7 تا 10» is not 710.
        numeric = {"inputmode": "numeric", "dir": "ltr", "data-format": "decimal"}
        said = {"aria-label": _("تعداد روز گارانتی"), "placeholder": _("تعداد روز")}
        kinds, days = UnfoldAdminSelectWidget(), UnfoldAdminTextInputWidget(numeric | said)
        super().__init__({"": kinds, self.DAYS: days}, attrs)
        self.offer()

    def offer(self, *first: tuple[str, Any]) -> None:
        none, full = Product.Warranty.choices
        kinds = [*first, none, (self.DAYS, _("چند روز پس از تحویل")), full]
        cast(Any, self.widgets[0]).choices = kinds

    def decompress(self, value: str | None) -> list[Any]:
        days = Product.Warranty.fixed_days(value)
        return [self.DAYS, days] if days else [value, None]

    def value_from_datadict(self, data: Any, files: Any, name: str) -> list[Any]:
        kind, days = super().value_from_datadict(data, files, name)
        # A page opened before the days had a box of their own sends «days_28» as the kind.
        return self.decompress(kind) if Product.Warranty.fixed_days(kind) else [kind, days]

    def get_context(self, name: str, value: Any, attrs: Any) -> dict[str, Any]:
        context: dict[str, Any] = super().get_context(name, value, attrs)
        # The label, the steps and an error lead to the first box by the name of the field.
        if id_ := context["widget"]["attrs"].get("id"):
            context["widget"]["subwidgets"][0]["attrs"]["id"] = id_
        return context

    def id_for_label(self, id_: str) -> str:
        return id_

    def render(self, name: str, value: Any, attrs: Any = None, renderer: Any = None) -> SafeString:
        return format_html(
            '<div class="warranty">{}</div>', super().render(name, value, attrs, renderer)
        )


class WarrantyField(forms.CharField):
    def to_python(self, value: Any) -> str:
        if isinstance(value, list):
            kind, days = value
            typed = to_latin_digits(str(days or "")).strip()
            value = f"days_{typed.lstrip('0')}" if kind == WarrantyWidget.DAYS else kind
        return cast(str, super().to_python(value))


NOT_FROM_THIS_SUPPLIER = _(
    "اگر پلن این متن را دارد ولی با این تأمین‌کننده نباید باشد، «موضوعیت ندارد» بنویسید."
)


class LinkTermsForm(forms.Form):
    """What the shop promises while it buys from one supplier. An empty box follows the plan."""

    warranty = WarrantyField(required=False, widget=WarrantyWidget, validators=[validate_warranty])
    delivery_hours = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=48,
        widget=UnfoldAdminTextInputWidget(
            {"inputmode": "numeric", "dir": "ltr", "data-format": "decimal"}
        ),
        help_text=_("بین ۱ تا ۴۸ ساعت."),
    )
    delivery_note = forms.CharField(
        required=False,
        widget=UnfoldAdminTextInputWidget,
        help_text=_(
            "مشتری این متن را به‌جای «تحویل تا … ساعت» می‌بیند. اگر مهلت این تأمین‌کننده را "
            "جدا نوشته‌اید، متن پلن نشان داده نمی‌شود."
        ),
    )
    important_note = forms.CharField(
        required=False,
        widget=OneParagraphWidget({"rows": 3}),
        help_text=NOT_FROM_THIS_SUPPLIER,
    )
    usage_notes = forms.CharField(
        required=False,
        widget=UnfoldAdminTextareaWidget({"rows": 4}),
        help_text=NOT_FROM_THIS_SUPPLIER,
    )
    refund_note = forms.CharField(
        required=False,
        widget=OneParagraphWidget({"rows": 2}),
        help_text=NOT_FROM_THIS_SUPPLIER,
    )
    delivery_template = forms.CharField(
        required=False,
        widget=UnfoldAdminTextareaWidget({"rows": 4}),
        help_text=_(
            "هر کس سفارش را تحویل می‌دهد این یادداشت را می‌بیند. اگر نباید تأمین‌کننده یا "
            "قیمتش را بداند، این‌جا ننویسید."
        ),
    )

    def __init__(self, link: PlanSupplierLink, plan: Plan, data: Any = None) -> None:
        super().__init__(data, initial=link.terms, prefix=f"terms-{link.pk}")
        own, same = plan.terms_from({}), gettext("مثل پلن")
        for name, field in self.fields.items():
            column = cast(Any, Plan._meta.get_field(name))
            field.label = column.verbose_name
            if name == "warranty":
                label = f"{same} ({own.get_warranty_display()})"
                cast(WarrantyWidget, field.widget).offer(("", label))
            elif name == "delivery_hours":
                field.widget.attrs["placeholder"] = (
                    f"{same} ({to_panel_digits(own.delivery_hours)})"
                )
            else:
                field.widget.attrs["placeholder"] = same
            if column.max_length and isinstance(field, forms.CharField) and name != "warranty":
                field.validators.append(MaxLengthValidator(column.max_length))

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or self.cleaned_data
        for name, value in list(cleaned.items()):  # A refused one leaves it.
            # Shown on the page the moment the shop buys from this one, without another look.
            if isinstance(value, str) and (found := PLACEHOLDER.search(value)):
                text = gettext("هنوز جای خالی «%(marker)s» دارد.")
                self.add_error(name, ValidationError(text % {"marker": found[0]}))
        return cleaned

    def terms(self) -> dict[str, Any]:
        return {name: value for name, value in self.cleaned_data.items() if value not in ("", None)}


# A comma stands only before three digits: «6,5» is six and a half to who types it, not 65.
_PRICE = re.compile(r"(?:\d{1,3}(?:[, ]\d{3})+|\d+)(?:\.\d{1,4})?")


class HandOfferForm(forms.Form):
    """A page the operator buys from themselves: no list says what it asks or whether it has any."""

    url = forms.URLField(
        label=_("لینک صفحه‌ی خرید"),
        max_length=500,
        assume_scheme="https",
        widget=UnfoldAdminTextInputWidget(
            {"inputmode": "url", "dir": "ltr", "autocomplete": "off", "placeholder": "https://"}
        ),
        help_text=_("سایت یا ربات تلگرامی که خودتان از آن می‌خرید. مشتری آن را نمی‌بیند."),
    )
    price = forms.CharField(
        label=_("قیمت خرید هر عدد"),
        max_length=24,
        widget=UnfoldAdminTextInputWidget(
            {"inputmode": "decimal", "dir": "ltr", "autocomplete": "off"}
        ),
        help_text=_("مبلغی که واقعاً می‌پردازید، با کارمزد."),
    )
    currency = forms.ChoiceField(
        label=_("واحد پول"),
        choices=[("USD", _("دلار (تتر)")), (supplier_feed.TOMAN, _("تومان"))],
        widget=UnfoldAdminSelectWidget,
        help_text=_("قیمت دلاری با نرخ تتر سایت به تومان حساب می‌شود."),
    )
    has_it = forms.BooleanField(label=_("الان موجود است"), required=False, initial=True)

    def __init__(self, link: PlanSupplierLink | None, data: Any = None, *, url: str = "") -> None:
        initial: dict[str, Any] = {"url": url}
        if link is not None:
            item: SupplierItem = link.supplier_item
            initial = {
                "url": item.purchase_url,
                "price": supplier_feed._trim_decimal_str(item.price_amount),
                "currency": item.price_currency,
                "has_it": item.stock_status == "in_stock",
            }
        super().__init__(
            data, initial=initial, prefix="hand" if link is None else f"hand-{link.pk}"
        )

    def clean_url(self) -> str:
        url = str(self.cleaned_data["url"])
        if urlsplit(url).scheme not in {"http", "https"}:
            raise ValidationError(URLValidator.message)
        return url

    def clean_price(self) -> Decimal:
        typed = to_latin_digits(self.cleaned_data["price"]).translate(str.maketrans("٫٬،", ".,,"))
        # A copied price brings its own spaces and direction marks along.
        typed = re.sub(r"[\u200e\u200f\u2066-\u2069]", "", re.sub(r"\s", " ", typed)).strip(" $")
        price = Decimal(re.sub(r"[, ]", "", typed)) if _PRICE.fullmatch(typed) else None
        if not price:
            raise ValidationError(_("قیمت را فقط با عدد بنویسید، مثل ۶٫۵ یا ۶۵۰٬۰۰۰."))
        return price

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or self.cleaned_data
        price, currency = cleaned.get("price"), cleaned.get("currency")
        if price is not None and currency == supplier_feed.TOMAN:
            if price != int(price) or price > MAX_TOMAN:
                self.add_error("price", _("قیمت تومانی را بدون اعشار بنویسید."))
            elif price < 1_000:
                self.add_error(
                    "price", _("این مبلغ برای تومان خیلی کم است. واحد پول را درست انتخاب کنید.")
                )
        elif price is not None and price > 3_000:
            self.add_error(
                "price", _("این مبلغ برای دلار خیلی زیاد است. واحد پول را درست انتخاب کنید.")
            )
        return cleaned

    def offer(self) -> HandOffer:
        return HandOffer(**{name: self.cleaned_data[name] for name in HandOffer.__annotations__})
