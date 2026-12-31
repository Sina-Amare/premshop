"""The boxes for what a plan promises, and the form of what one of its suppliers changes of that."""

from __future__ import annotations

from typing import Any, cast

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import MaxLengthValidator
from django.utils.html import format_html
from django.utils.safestring import SafeString
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from unfold.widgets import (
    UnfoldAdminSelectWidget,
    UnfoldAdminTextareaWidget,
    UnfoldAdminTextInputWidget,
)

from apps.catalog.models import Plan, PlanSupplierLink, Product, validate_warranty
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
