"""The operator's tool until S7: a product, its specs and its plans on one form.

The bar from the step plan: a full product — specs and two plans — in under two
minutes. Everything here serves that: inlines instead of three separate pages,
spec titles suggested from the ones already used, and the promotion rules
surfacing as Persian form errors under the field they are about (they are
database CHECKs that Django validates in full_clean, so the form and the
database can never disagree; models.ChecksNameTheirField files each message).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar, cast

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import MaxValueValidator
from django.db import connection, transaction
from django.db.models import (
    Case,
    IntegerField,
    Max,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Least
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone, translation
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin, StackedInline, TabularInline
from unfold.decorators import display
from unfold.widgets import (
    UnfoldAdminCheckboxSelectMultipleWidget,
    UnfoldAdminSelectWidget,
    UnfoldAdminTextareaWidget,
    UnfoldAdminTextInputWidget,
)

from apps.catalog import pricing, supplier_watch
from apps.catalog.admin_form import CalmFormMixin
from apps.catalog.admin_guide import build_guide, manage_supply_url
from apps.catalog.admin_lists import (
    NOTHING,
    PlanSupplierFilter,
    SellingFilter,
    SupplierFilter,
    amount,
    missing_cell,
    pill,
    plan_supply,
    price_note,
    price_range,
    product_supply,
    promotion_note,
    row_change_url,
    sale_state,
    stock_cell,
    supply_column,
    with_supply,
)
from apps.catalog.admin_preview import PreviewAdminMixin
from apps.catalog.delete_page import (
    BannerDeleteMixin,
    CategoryDeleteMixin,
    PlanDeleteMixin,
    ProductDeleteMixin,
    cart_loss,
)
from apps.catalog.form_layout import cost_source, offer_in_use
from apps.catalog.models import (
    MAX_PLAN_DAYS,
    NO_AVAILABLE_PLAN,
    PRICE_FIELDS,
    Banner,
    Category,
    PageRow,
    Plan,
    PlanSupplierLink,
    PlanWatchState,
    Product,
    ProductQuestion,
    ProductSection,
    ProductSpec,
    category_product_count,
    placeholders_in,
    unreviewed_input,
)
from apps.catalog.placements import status_meaning
from apps.catalog.views import product_page
from apps.core.admin_delete import HideLinkRows
from apps.core.admin_lists import ListPageMixin, PanelChangeList
from apps.core.admin_return import ReturnToAdminMixin
from apps.core.admin_site import PanelSearchResult
from apps.core.form_snapshot import KeepsNewerValues, MarkField, NewerRowsFormSet
from apps.core.formatting import (
    panel_jalali,
    panel_join,
    panel_moment,
    panel_percent,
    panel_toman,
    to_latin_digits,
    to_panel_digits,
)
from apps.core.panel_dates import ends_the_day
from apps.core.panel_files import PanelFileInput
from apps.core.panel_links import read_return_to
from apps.core.richtext import isolate_latin

# The two freshness lists. A toman price follows the exchange rate week by
# week; a provider's features and terms move more slowly.
STALE_PRICE_DAYS = 7
STALE_FACTS_DAYS = 30

# Unfold's badge variant per status, keyed off the stored value. A label is a
# translated word, so a map keyed off labels greys every badge the moment the
# language switch is used, and Unfold falls through to grey without raising.
#
# A draft has a variant of its own (templates/unfold/helpers/label.html): amber means
# attention here, the blue of `info` work in progress, and a draft is neither (ADR-0016).
STATUS_VARIANTS: dict[str, str] = {
    Product.Status.ACTIVE: "success",
    Product.Status.DRAFT: "draft",
    Product.Status.UNAVAILABLE: "danger",
}


class SuggestingTextInput(UnfoldAdminTextInputWidget):
    """A text input suggesting the titles already in use, from the one list under
    the spec table (spec_titles.html).

    The operator types «ری» and sees «ریجن»; the same fact is spelled the same
    way on every product, which is what makes a spec table read as one system
    rather than as thirty separate opinions. Free text is still allowed — the
    list suggests, it does not constrain.

    Unfold's own text widget, so the box has Unfold's border: a plain
    TextInput rendered borderless and invisible in an empty row.
    """

    def __init__(self, attrs: dict[str, Any] | None = None) -> None:
        super().__init__({**(attrs or {}), "list": "spec-title-suggestions"})


class BrandColourWidget(UnfoldAdminTextInputWidget):
    def __init__(self, product: Product | None, attrs: Any = None) -> None:
        super().__init__(attrs)
        self.product = product

    def render(self, name: str, value: Any, attrs: Any = None, renderer: Any = None) -> SafeString:
        return super().render(name, value, attrs, renderer) + render_to_string(
            "admin/catalog/brand_colour.html", {"product": self.product}
        )


class WarrantyWidget(forms.MultiWidget):
    """The kind, and beside it the number of days, which shows only for that kind (.warranty)."""

    DAYS = "days"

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


class DraggedRowForm(KeepsNewerValues):
    """A row of a dragged inline, which a drag alone does not fill in."""

    def locked_row(self) -> Any:
        # Read after the product was locked (ProductAdmin.get_form), and written only there.
        return self.instance

    def has_changed(self) -> bool:
        # Unfold numbers every row of the table on a drop, the blank extra
        # rows too. Counted as a change, the move made the formset demand a
        # title for each blank row, and every drag ended in a failed save.
        if self.instance.pk is None:
            return any(name != "sort_order" for name in self.changed_data)
        return super().has_changed()


ROWS_ADDED = _(
    "%(rows)s ردیف ناقص جدید به این محصول اضافه شده که اینجا نمی‌بینید. با وضعیت "
    "«%(status)s» ذخیره کنید، بعد صفحه را دوباره باز کنید و آن ردیف‌ها را کامل کنید."
)


SEE_IT_FIRST = _(
    "این محصول از بیرون پنل عوض شده است. صفحه‌اش را باز و بررسی کنید و از همان‌جا منتشر کنید."
)
LEAVES_UNSEEN = _(
    "محصول فعلی این پلن از بیرون پنل عوض شده است. اول صفحه‌ی آن محصول را باز، بررسی و ذخیره کنید."
)


def row_problems(row: PageRow) -> list[str]:
    """What this stored row lacks before its product may go live."""
    found = [message for _field, message in placeholders_in(row)]
    if isinstance(row, Plan) and row.lacks_input_decision:
        found.append(unreviewed_input(row))
    return found


class ProductSpecForm(DraggedRowForm):
    class Meta:
        model = ProductSpec
        fields = ["title", "value", "is_key", "sort_order"]
        widgets = {"title": SuggestingTextInput}


class ProductRowsFormSet(NewerRowsFormSet):
    """The rows under one product on its form, checked as the submitted whole.

    Each row checks itself, its placeholders included (models.PageRow). What
    this adds is what only the rows together can say: going live needs an
    available plan, and a second «پیش از خرید» is refused, which the database
    refuses as well but cannot say so for two rows that are both new.
    """

    # The operator may not change the stored rows, so ProductForm asks them.
    only_shown: ClassVar[bool] = False

    def clean(self) -> None:
        super().clean()
        rows = [form for form in self.forms if self.is_kept(form)]
        if self.model is ProductSection:
            kinds = [form.cleaned_data.get("kind") for form in rows]
            if kinds.count(ProductSection.Kind.BEFORE_BUYING) > 1:
                raise ValidationError(
                    _("هر محصول فقط یک بخش «پیش از خرید» دارد. بخش اضافه را حذف کنید.")
                )
        product = self.instance
        if product.status != Product.Status.ACTIVE:
            return
        if product.is_live_in_db():
            if self.model is Plan:
                for form in rows:
                    ask_for_activation(form)
            return
        # A row added elsewhere since this page was opened is not on it, and goes live with it.
        on_page = [form.instance.pk for form in self.initial_forms]
        added = list(
            self.model._default_manager.filter(product_id=product.pk).exclude(pk__in=on_page)
        )
        if self.model is Plan:
            if not any(plan.is_available for plan in [*(form.instance for form in rows), *added]):
                raise ValidationError(NO_AVAILABLE_PLAN)
            for form in rows:
                if self.only_shown and form.instance.pk is not None:
                    continue
                # Checkout refuses a plan whose activation details nobody decided.
                if form.instance.lacks_input_decision and "input_type" not in form.errors:
                    form.add_error("input_type", unreviewed_input(form.instance))
        incomplete = [found for row in added if (found := row_problems(row))]
        if incomplete and not self.only_shown:
            stored = Product.objects.get(pk=product.pk)
            words = {
                "rows": to_panel_digits(len(incomplete)),
                "status": stored.get_status_display(),
            }
            problems = [message for found in incomplete for message in found]
            raise ValidationError([ROWS_ADDED % words, *problems])

    def save_new(self, form: forms.ModelForm, commit: bool = True) -> Any:
        # A row added on the form cannot be dragged until it is saved, so it
        # arrives with the default order, which put it first. It goes last.
        if commit and "sort_order" not in form.changed_data:
            last = self.model._default_manager.filter(product=self.instance).aggregate(
                last=Max("sort_order")
            )["last"]
            form.instance.sort_order = 0 if last is None else last + 1
        return super().save_new(form, commit)

    def is_kept(self, form: forms.ModelForm) -> bool:
        """Whether `form` is a row that will exist once this formset is saved."""
        if getattr(form, "cleaned_data", {}).get("DELETE"):
            return False
        return form.instance.pk is not None or form.has_changed()


class OneParagraphWidget(UnfoldAdminTextareaWidget):
    """Shown to the customer as one paragraph, so its lines are joined before they are counted."""

    def value_from_datadict(self, data: Any, files: Any, name: str) -> str | None:
        value = super().value_from_datadict(data, files, name)
        return None if value is None else " ".join(value.split())


class ProductForm(KeepsNewerValues):
    """The product's own fields; Product.clean() asks the publishing rule of them.

    The rows are asked by their own forms, which exist only for an inline this
    operator may change. Going live, the rows of any other inline are read as
    stored, or they would reach the page unasked.
    """

    OUTSIDE: ClassVar[str] = "saved from outside"

    unseen: ClassVar[list[type[PageRow]]] = []
    # With the plans on the page, even only to look at, their formset asks for one on sale.
    plans_on_page: ClassVar[bool] = True

    class Meta:
        widgets = {
            "additional_categories": UnfoldAdminCheckboxSelectMultipleWidget,
            "important_note": OneParagraphWidget(attrs={"rows": 3}),
            "warranty": WarrantyWidget,
        }
        field_classes = {"warranty": WarrantyField}
        # Said here and not on the model, where a changed word is a migration.
        help_texts = {
            "renewable": _(
                "فقط وقتی روشنش کنید که همین اکانت را تمدید می‌کنید. مشتری این را در "
                "صفحه‌ی محصول می‌بیند."
            ),
            "delivery_note": _(
                "مشتری این متن را به‌جای «تحویل تا … ساعت» می‌بیند. مهلت تحویل سفارش "
                "عوض نمی‌شود."
            ),
            "delivery_template": _("این یادداشت را موقع تحویل سفارش، کنار فرم تحویل می‌بینید."),
            "refund_note": _(
                "اگر شرایط بازگشت وجه این محصول با بقیه‌ی فروشگاه فرق دارد، فرقش را در "
                "یک جمله بنویسید."
            ),
            "important_note": _(
                "مشتری این را بالای دکمه‌ی خرید، در سبد خرید و کنار سفارشش می‌بیند. اگر "
                "نکته‌ای ندارید، خالی بگذارید."
            ),
            "official_price_image": _(
                "عکس قیمت در سایت سازنده، برای همه‌ی پلن‌ها. مشتری آن را کنار «قیمت رسمی» پلن "
                "می‌بیند، پس آن قیمت را هم بنویسید. فقط بخش قیمت در عکس باشد تا روی موبایل "
                "خوانده شود."
            ),
            # What the date is for stands in the note under it (placements.py).
            "facts_checked_on": "",
            "sources": _(
                "لینک منبع‌های رسمی اطلاعات محصول، هر کدام در یک سطر. مشتری این‌ها را نمی‌بیند."
            ),
        }

    def _sign(self, marks: dict[str, str]) -> str:
        # A page that comes back keeps the mark of its first opening: it shows no row added since.
        opened = getattr(self, "opened_outside", str(self.instance.outside_saved_at))
        return super()._sign(marks | {self.OUTSIDE: opened})

    def _opened_with(self, posted: str) -> dict[str, str] | None:
        opened = super()._opened_with(posted)
        self.opened_outside = (opened or {}).pop(self.OUTSIDE, "")
        return opened

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        if saved := self.instance.outside_saved_at:
            if not hasattr(self, "opened_outside"):
                self._opened_with(cleaned.get(self.mark_name) or "")
            if self.opened_outside == str(saved):
                self.instance.outside_saved_at = None  # The operator has seen what came.
        main = self.cleaned_data.get("category")
        if main is not None and main in self.cleaned_data.get("additional_categories", ()):
            self.add_error(
                "additional_categories", _("دسته‌بندی اصلی را در «دسته‌بندی‌های دیگر» تکرار نکنید.")
            )
        product = self.instance
        if self.cleaned_data.get("status") == Product.Status.ACTIVE and not product.is_live_in_db():
            for model in self.unseen:
                rows = list(cast(Any, model)._default_manager.filter(product_id=product.pk))
                found = [message for row in rows for message in row_problems(row)]
                if (
                    model is Plan
                    and not self.plans_on_page
                    and not any(plan.is_available for plan in rows)
                ):
                    found.append(str(NO_AVAILABLE_PLAN))
                for message in found:
                    # Above the form: under «وضعیت» it would take the
                    # status out of the instance, and the rest of the
                    # rule would not be asked in this save.
                    self.add_error(None, message)
        return cleaned


class ProductSpecInline(TabularInline):
    model = ProductSpec
    form = ProductSpecForm
    formset = ProductRowsFormSet
    show_title = False
    # `sort_order` has to be among the fields even though nobody types it:
    # Unfold's drag writes the new order into that input, and without the
    # input a drag reordered the rows on screen and saved nothing.
    fields = ["title", "value", "is_key", "sort_order"]
    ordering = ["sort_order", "id"]
    template = "admin/catalog/product/specs_inline.html"
    template_after = "admin/catalog/product/spec_titles.html"
    # Drag the row instead of typing a number into it. The owner could not
    # read «ترتیب نمایش» and no wording fixes that: a sort key is a control
    # problem, not a labelling one.
    ordering_field = "sort_order"
    hide_ordering_field = True

    def get_extra(self, request: HttpRequest, obj: Any = None, **kwargs: Any) -> int:
        # One blank row to start from. Three of them under a finished table were half a
        # phone screen each and looked like facts somebody forgot.
        return 0 if obj is not None and obj.specs.exists() else 1


def ask_for_activation(form: forms.ModelForm) -> None:
    """A plan put on sale now needs the decision checkout asks for. One left undecided long ago
    holds up no other edit; its state in the list says it (`sale_state`)."""
    put_on_sale = form.instance.pk is None or {"input_type", "is_available"} & {*form.changed_data}
    if put_on_sale and form.instance.lacks_input_decision and "input_type" not in form.errors:
        form.add_error("input_type", unreviewed_input(form.instance))


NOT_FOR_THIS_PLAN = _("اگر محصول این متن را دارد ولی این پلن نباید، «موضوعیت ندارد» بنویسید.")

OWN_TERMS = (
    _("شرایط این پلن"),
    {
        "fields": [
            ("delivery_type", "delivery_hours"),
            ("warranty", "renewable"),
            "delivery_note",
            "refund_note",
            "important_note",
            "usage_notes",
            "delivery_template",
        ],
        "classes": ["section-own-terms", "folded"],
    },
)


class PlanForm(KeepsNewerValues):
    """A plan on its own page and as a row of its product's form.

    The inline gives the model and its fieldsets the fields. The mark of the values the page was
    opened with is required here: a price or a stock written back from an old page is money lost
    (apps/core/form_snapshot.py)."""

    class Meta:
        # Said here and not on the model, where a changed word is a migration.
        labels = {"is_available": _("در حال فروش")}
        field_classes = {"warranty": WarrantyField}
        # Dollars and cents, where every other price of the panel is a whole toman.
        widgets = {
            "warranty": WarrantyWidget,
            "official_price_usd": UnfoldAdminTextInputWidget(
                attrs={"inputmode": "decimal", "dir": "ltr", "data-format": "decimal"}
            ),
            "important_note": OneParagraphWidget(attrs={"rows": 3}),
        }
        error_messages = {
            "official_price_usd": {
                "invalid": _("فقط عدد بنویسید، مثل 19.99."),
                "max_digits": _("عدد خیلی بزرگ است."),
                "max_whole_digits": _("عدد خیلی بزرگ است."),
                "max_decimal_places": _("تا دو رقم اعشار بنویسید."),
            }
        }
        help_texts = {
            "duration_days": _(
                "برای گیفت کارت یا لایسنس دائمی که تاریخ پایان ندارد، خالی بگذارید."
            ),
            "cost_price": _("سود فروش با این عدد حساب می‌شود. مشتری آن را نمی‌بیند."),
            "min_profit": _(
                "اگر سود از این کمتر شود، قیمت فروش خودش بالا می‌رود. اگر نمی‌خواهید، خالی بگذارید."
            ),
            "official_price_usd": _(
                "قیمت همین مدت در سایت سازنده. مشتری آن را وقتی می‌بیند که نرخ تتر ثبت شده باشد "
                "و این قیمت به تومان از قیمت ما بیشتر باشد."
            ),
            "promo_starts_at": _("اگر تخفیف باید همین حالا شروع شود، خالی بگذارید."),
            "promo_ends_at": _(
                "برای تخفیف بدون پایان، خالی بگذارید. اگر تاریخ بگذارید، سایت شمارش "
                "معکوس نشان می‌دهد."
            ),
            "stock_quantity": _(
                "با هر سفارش کم می‌شود و اگر سفارش بدون پرداخت لغو شود، برمی‌گردد. "
                "برای موجودی نامحدود، خالی بگذارید."
            ),
            "telegram_required": _(
                "اگر نوع اطلاعات فعال‌سازی را انتخاب کردید، این را هم انتخاب کنید."
            ),
            "is_available": _(
                "اگر خاموش باشد، مشتری نمی‌تواند این پلن را بخرد. اگر محصول پلن دیگری در حال "
                "فروش دارد، این پلن در صفحه‌اش هم دیده نمی‌شود."
            ),
            "supplier_url": _("لینک صفحه‌ای که این محصول را از آن می‌خرید. مشتری آن را نمی‌بیند."),
            "sort_order": _("هرچه عدد کمتر باشد، پلن در صفحه‌ی محصول بالاتر می‌آید."),
            "delivery_note": _(
                "مشتری این متن را به‌جای «تحویل تا … ساعت» می‌بیند. اگر مهلت این پلن را جدا "
                "نوشته‌اید، متن محصول برای این پلن نشان داده نمی‌شود."
            ),
            "refund_note": NOT_FOR_THIS_PLAN,
            "important_note": NOT_FOR_THIS_PLAN,
            "usage_notes": NOT_FOR_THIS_PLAN,
            "delivery_template": _("این یادداشت را موقع تحویل سفارش، کنار فرم تحویل می‌بینید."),
        }

    form_mark = None  # type: ignore[assignment]  # its place is taken by the next line
    stock_version = MarkField()

    mark_name = "stock_version"
    mark_required = True
    changed_words: ClassVar[dict[str, Any]] = {
        "stock_quantity": _(
            "موجودی این پلن در همین فاصله عوض شده و الان %(value)s است. اگر دوباره "
            "ذخیره کنید، عدد شما ثبت می‌شود."
        )
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        ends_the_day(self, "promo_ends_at")
        if "stock_quantity" in self.fields:
            self.fields["stock_quantity"].error_messages["min_value"] = _(
                "موجودی نمی‌تواند منفی باشد."
            )
        if "duration_days" in self.fields:
            self.fields["duration_days"].validators.append(
                MaxValueValidator(
                    MAX_PLAN_DAYS,
                    _("مدت پلن نمی‌تواند بیشتر از ۱۰ سال (۳۶۶۰ روز) باشد."),
                )
            )
        self._say_what_empty_terms_follow()
        if "supplier_url" in self.fields:
            # Django's own link under the box would leave the form. The section has a button.
            self.fields["supplier_url"].widget.template_name = "django/forms/widgets/url.html"
        if "cost_price" in self.fields and self.instance.pk:
            box = self.add_prefix("cost_price")
            offer, cost = offer_in_use(self.instance)
            if offer is not None and cost is None and self.instance.min_profit is None:
                self.fields["cost_price"].help_text = _(
                    "قیمت تأمین‌کننده هنوز به تومان حساب نشده است. فعلاً اگر قیمت "
                    "فروش از این عدد کمتر باشد، فروش متوقف می‌شود."
                )
            if cost is not None:
                # The supplier's price, whatever a page opened before the link still holds.
                self.fields["cost_price"].disabled = True
                self.fields["cost_price"].required = False
            elif self.is_bound and box not in self.data:
                # Opened while a supplier gave the cost, the page had no box to answer in.
                data = cast(Any, self.data).copy()
                data[box] = str(self.instance.cost_price)
                self.data = data

    def _say_what_empty_terms_follow(self) -> None:
        """An empty term is the product's. On the plan's own page that one is not on screen."""
        product = self.instance.product if self.prefix is None and self.instance.pk else None
        same = gettext("مثل محصول")
        for name in Plan.TERMS:
            if name not in self.fields:
                continue
            label = same
            if product and name in ("delivery_type", "warranty", "delivery_hours", "renewable"):
                value: Any = getattr(product, name)
                if name == "renewable":
                    value = gettext("بله") if value else gettext("خیر")
                elif name == "delivery_hours":
                    value = to_panel_digits(value)
                else:
                    value = getattr(product, f"get_{name}_display")()
                label = f"{same} ({value})" if value else same
            widget: Any = self.fields[name].widget
            if name == "renewable":
                yes, no = ("true", gettext("بله")), ("false", gettext("خیر"))
                widget.choices = [("unknown", label), yes, no]
            elif name == "warranty":
                widget.offer(("", label))
            elif name == "delivery_type":
                field = cast(Any, self.fields[name])
                field.choices = [("", label), *(pair for pair in field.choices if pair[0])]
            else:
                widget.attrs["placeholder"] = label

    def clean_sale_price(self) -> Decimal | None:
        # The shop calls a plan at zero «رایگان» and puts it in the cart at once, so one
        # cleared or mistyped box gave products away with only a warning after the fact.
        price: Decimal | None = self.cleaned_data["sale_price"]
        if price is not None and price <= 0:
            raise ValidationError(_("قیمت فروش باید بیشتر از صفر باشد."))
        return price

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        end = cleaned.get("promo_ends_at")
        # Only a discount typed now. One that ended last month stays open to every other edit.
        typed = {"promo_price", "promo_starts_at", "promo_ends_at"} & {*self.changed_data}
        if typed and cleaned.get("promo_price") and end and end <= timezone.now():
            self.add_error("promo_ends_at", ValidationError(_("این تاریخ گذشته است."), "past"))
        return cleaned

    def _post_clean(self) -> None:
        super()._post_clean()  # type: ignore[misc]
        # On the plan's own page. A row of the product's form is asked by its formset, which knows
        # whether the product stays on the site.
        if self.prefix is None and self.instance.pk and self.instance.product.is_live_in_db():
            ask_for_activation(self)

    def locked_row(self) -> Plan:
        """Checkout locks products before plans, so this does too."""
        plan = Plan.objects.filter(pk=self.instance.pk)
        product_ids = set(plan.values_list("product_id", flat=True))
        if product := self.cleaned_data.get("product"):
            product_ids.add(product.pk)
        list(Product.objects.select_for_update().filter(pk__in=product_ids).order_by("pk"))
        now = plan.select_for_update().first()
        if now is None or now.product_id not in product_ids:
            raise ValidationError(_("اطلاعات محصول تغییر کرده است. صفحه را دوباره باز کنید."))
        if product and product.pk != now.product_id and now.product.outside_saved_at:
            self.add_error("product", LEAVES_UNSEEN)
        return now


# What a plan costs, said outright or by what it has to leave.
COST_FIELDS = ("cost_price", "min_profit", "cost_before_stopgap")


def readable_plan_fieldsets(
    fieldsets: Any, request: HttpRequest, *, hidden: tuple[str, ...]
) -> list[Any]:
    """A plan's sections as this person may read them (ADR-0014): the supplier is the owner's, and
    what a plan costs is for whoever may change it. The cost is a required field, so an editor
    cannot do without it."""
    readable = []
    for name, options in fieldsets:
        if options["fields"] == ["supplier_url"] and not request.user.is_superuser:
            continue
        if hidden:
            lines = [
                (
                    tuple(field for field in line if field not in hidden)
                    if isinstance(line, tuple)
                    else line
                )
                for line in options["fields"]
            ]
            options = {**options, "fields": lines}
        readable.append((name, options))
    return readable


class ReadableHistoryMixin(ModelAdmin):
    """The history without what an approval noted about the supplier, for all but the owner."""

    def history_view(
        self, request: HttpRequest, object_id: str, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        response = super().history_view(request, object_id, extra_context)
        if not request.user.is_superuser and isinstance(response, TemplateResponse):
            with_cost = request.user.has_perm("catalog.change_plan")
            for entry in (response.context_data or {}).get("action_list", ()):
                # On the page only; the stored entry stays whole.
                entry.change_message = supplier_watch.public_change_message(
                    entry.change_message, with_cost=with_cost
                )
        return response


def without_deleting(form: Any, name: str) -> None:
    """The menu beside a choice of another record opens it or adds one. Its red «حذف» would take a
    whole category, or a product with its plans, from the middle of a form about something else."""
    if name in form.base_fields:
        form.base_fields[name].widget.can_delete_related = False


@admin.display(description=_("موجودی فعلی"))
def stock_levels(obj: Plan) -> str:
    if obj.stock_left is None:
        return gettext("نامحدود")
    return gettext("%(available)s تا مانده") % {"available": to_panel_digits(obj.stock_left)}


class PlanInline(StackedInline):
    model = Plan
    verbose_name_plural = _("پلن‌ها و قیمت")
    form = PlanForm
    formset = ProductRowsFormSet
    extra = 1
    show_title = False
    ordering = ["sort_order", "id"]
    ordering_field = "sort_order"
    hide_ordering_field = True
    template = "admin/catalog/product/rows_inline.html"
    # A plan's price and stock are always on screen; a closed line says what the rest holds.
    fieldsets = [
        (
            None,
            {
                "fields": [
                    ("title", "duration_days"),
                    ("cost_price", "sale_price", "min_profit", "official_price_usd"),
                    ("stock_version", "stock_quantity", "max_quantity", "is_available"),
                    # A row of its own: Unfold hides the whole row that holds
                    # the ordering field, and while it shared one with title
                    # and duration no screen could add a plan.
                    "sort_order",
                ],
                "classes": ["section-price"],
            },
        ),
        (
            _("قیمت تخفیفی"),
            {
                "fields": ["promo_price", ("promo_starts_at", "promo_ends_at")],
                "classes": ["section-promo", "folded"],
            },
        ),
        (
            _("اطلاعات فعال‌سازی"),
            {
                "fields": [("input_type", "telegram_required"), "customer_input_label"],
                "classes": ["section-activation", "folded"],
            },
        ),
        OWN_TERMS,
        (
            _("تأمین‌کننده"),
            {"fields": ["supplier_url"], "classes": ["section-supply"]},
        ),
    ]

    def get_fieldsets(self, request: HttpRequest, obj: Any = None) -> Any:
        hidden: tuple[str, ...] = COST_FIELDS
        if self.has_change_permission(request, obj):
            hidden = ()
        elif self.has_add_permission(request, obj):
            # A new plan needs its cost. The least profit can wait for whoever may change plans:
            # the rows of the plans there are would show theirs.
            hidden = ("min_profit",)
        return readable_plan_fieldsets(super().get_fieldsets(request, obj), request, hidden=hidden)

    def get_extra(self, request: HttpRequest, obj: Any = None, **kwargs: Any) -> int:
        # A new product needs its first plan; on one that has plans, a blank row at the
        # end read as a plan left unfinished.
        return 0 if obj is not None and obj.plans.exists() else 1

    def get_queryset(self, request: HttpRequest) -> QuerySet[Plan]:
        # A row's title is the plan's name, which names its product (Plan.__str__).
        return with_supply(super().get_queryset(request), request)


class ProductSectionForm(DraggedRowForm):
    class Meta:
        model = ProductSection
        fields = ["kind", "title", "body", "image", "image_alt", "video", "poster", "sort_order"]
        widgets = {"video": PanelFileInput(attrs={"accept": "video/mp4"})}
        help_texts = {
            "title": _(
                "اگر خالی بگذارید، نام همین نوع بخش تیتر می‌شود. فقط «متن آزاد» بدون "
                "تیتر می‌ماند."
            ),
        }

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        # Only a text typed now: an old row with no picture stays open to every other edit. A
        # picture that was itself refused is not in `cleaned`, and has its own answer.
        described = "image_alt" in self.changed_data and cleaned.get("image_alt")
        if described and not cleaned.get("image", True):
            self.add_error(
                "image_alt",
                _("این بخش تصویری ندارد. تصویر را انتخاب کنید یا این متن را پاک کنید."),
            )
        return cleaned


class ProductSectionInline(StackedInline):
    """The page's prose, one row per section, in the order the operator drags.

    No row until one is added: a product needs only the kinds that suit it,
    and the guide above the rows says what each kind is for.
    """

    model = ProductSection
    form = ProductSectionForm
    formset = ProductRowsFormSet
    extra = 0
    show_title = False
    ordering = ["sort_order", "id"]
    ordering_field = "sort_order"
    hide_ordering_field = True
    template = "admin/catalog/product/rows_inline.html"
    rows_fold = True
    template_before = "admin/catalog/product/section_guide.html"
    # `sort_order` on a row of its own, as on PlanInline: Unfold hides the row
    # that holds the ordering field.
    fields = ["kind", "title", "body", ("image", "image_alt"), ("video", "poster"), "sort_order"]

    def formfield_for_choice_field(self, db_field: Any, request: HttpRequest, **kwargs: Any) -> Any:
        if db_field.name == "kind":
            # A blank first, as on delivery_type: with a kind chosen in
            # advance, a row added and left empty would save as a section.
            kwargs["choices"] = db_field.get_choices(
                include_blank=True, blank_choice=[("", _("Select value"))]
            )
        return super().formfield_for_choice_field(db_field, request, **kwargs)


class ProductQuestionForm(DraggedRowForm):
    class Meta:
        model = ProductQuestion
        fields = ["question", "answer", "sort_order"]
        # An answer is a sentence or two; the default box is ten lines.
        widgets = {"answer": UnfoldAdminTextareaWidget(attrs={"rows": 4})}
        help_texts = {
            "question": _("سؤال را به زبان خود خریدار بنویسید، همان‌طور که در تلگرام می‌پرسد."),
            "answer": _("اصل جواب را در جمله‌ی اول بنویسید. معمولاً یکی دو جمله کافی است."),
        }


class ProductQuestionInline(StackedInline):
    model = ProductQuestion
    form = ProductQuestionForm
    formset = ProductRowsFormSet
    extra = 0
    show_title = False
    ordering = ["sort_order", "id"]
    ordering_field = "sort_order"
    hide_ordering_field = True
    template = "admin/catalog/product/rows_inline.html"
    rows_fold = True
    fields = ["question", "answer", "sort_order"]


class WarrantyFilter(admin.SimpleListFilter):
    title = _("گارانتی")
    parameter_name = "warranty"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        used = {*Product.objects.order_by().values_list("warranty", flat=True).distinct()}
        # Still named when the last product that had it was just changed.
        if Product.Warranty.fixed_days(chosen := self.value() or ""):
            used.add(chosen)
        days = sorted(used - {*Product.Warranty.values}, key=Product.Warranty.fixed_days)
        none, full = Product.Warranty.values
        return [(value, Product.Warranty.text(value)) for value in (none, *days, full)]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Any]) -> QuerySet[Any]:
        return queryset.filter(warranty=self.value()) if self.value() else queryset


class StaleFactsFilter(admin.SimpleListFilter):
    title = _("نیاز به بررسی")
    parameter_name = "facts"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        return [
            ("stale", _("اطلاعات متغیر، بررسی‌نشده در ۳۰ روز اخیر")),
            ("no_notes", _("منتشرشده، بدون نکات استفاده")),
        ]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Product]) -> QuerySet[Product]:
        if self.value() == "no_notes":
            # Live before publishing asked for it; taken down, it cannot go back up.
            return queryset.filter(status=Product.Status.ACTIVE, usage_notes="")
        if self.value() != "stale":
            return queryset
        cutoff = timezone.localdate() - timedelta(days=STALE_FACTS_DAYS)
        return queryset.filter(time_sensitive=True).filter(
            Q(facts_checked_on__isnull=True) | Q(facts_checked_on__lt=cutoff)
        )


class PromoFilter(admin.SimpleListFilter):
    """The plans the home page counts under «پلن با قیمت تخفیفی»."""

    title = _("قیمت تخفیفی")
    parameter_name = "promo"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        return [("running", _("الان روی سایت")), ("ending", _("تا ۴۸ ساعت دیگر تمام می‌شود"))]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Plan]) -> QuerySet[Plan]:
        if self.value() not in {"running", "ending"}:
            return queryset
        # Through effective_price, the one price rule, like the home page's count.
        live = queryset.filter(product__in=Product.objects.public()).select_related(None)
        if self.value() == "ending":
            from apps.catalog.dashboard import ENDING_SOON

            live = live.filter(promo_ends_at__lte=timezone.now() + ENDING_SOON)
        return queryset.filter(pk__in=[plan.pk for plan in live if plan.promotion_is_active])


class PublicStockFilter(admin.SimpleListFilter):
    title = _("موجودی")
    parameter_name = "public_stock"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        return [("out", _("ناموجود در سایت"))]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Plan]) -> QuerySet[Plan]:
        if self.value() == "out":
            return queryset.filter(product__in=Product.objects.public()).filter(
                Q(is_available=False) | Q(stock_quantity=0) | Q(supplier_stock=0)
            )
        return queryset


class StalePriceFilter(admin.SimpleListFilter):
    title = _("بررسی قیمت")
    parameter_name = "price_checked"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        return [("stale", _("بیش از ۷ روز پیش، یا هرگز"))]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Plan]) -> QuerySet[Plan]:
        if self.value() != "stale":
            return queryset
        cutoff = timezone.now() - timedelta(days=STALE_PRICE_DAYS)
        return queryset.filter(
            Q(price_confirmed_at__isnull=True) | Q(price_confirmed_at__lt=cutoff)
        )


class CopySectionsForm(forms.Form):
    source = forms.ModelChoiceField(
        queryset=Product.objects.none(),
        label=_("از محصول"),
        widget=UnfoldAdminSelectWidget,
        empty_label=_("Select value"),
    )

    def __init__(self, *args: Any, targets: list[Product], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        others = Product.objects.exclude(pk__in=[target.pk for target in targets])
        self.fields["source"].queryset = (  # type: ignore[attr-defined]
            others.filter(sections__isnull=False, outside_saved_at=None).distinct().order_by("name")
        )


class MoveCategoryForm(forms.Form):
    category = forms.ModelChoiceField(
        queryset=Category.objects.order_by("sort_order", "name"),
        label=_("دسته‌بندی اصلی"),
        widget=UnfoldAdminSelectWidget,
        empty_label=_("Select value"),
    )


def copy_sections_onto(source: Product, target: Product) -> tuple[list[ProductSection], bool]:
    """Every section of `source` as new rows at the end of `target`.

    A copy is a row of its own, so editing it never changes the page it came
    from. Its media refer to the same stored files, which nothing deletes; a new
    upload on either row is a new file. A «پیش از خرید» is left out when
    `target` already has one, and the second value says so.
    """
    existing = target.sections.all()
    has_before_buying = existing.filter(kind=ProductSection.Kind.BEFORE_BUYING).exists()
    start = (existing.aggregate(last=Max("sort_order"))["last"] or 0) + 1
    copies = [
        ProductSection(
            product=target,
            kind=section.kind,
            title=section.title,
            body=section.body,
            image=section.image.name,
            image_alt=section.image_alt,
            video=section.video.name,
            poster=section.poster.name,
            sort_order=start + position,
        )
        for position, section in enumerate(source.sections.all())
        if not (has_before_buying and section.kind == ProductSection.Kind.BEFORE_BUYING)
    ]
    skipped = len(copies) < source.sections.count()
    return ProductSection.objects.bulk_create(copies), skipped


def reasons_message(headline: str, problems: list[str]) -> SafeString:
    # A list, as on the form: run together, they were a paragraph nobody scans.
    reasons = format_html_join("", "<li>{}</li>", ((problem,) for problem in problems))
    return format_html('{}<ul class="panel-reasons">{}</ul>', headline, reasons)


def _money(value: Decimal | None) -> str:
    return "خالی" if value is None else panel_toman(value)


def price_changes(form: forms.ModelForm) -> list[str]:
    """Each price `form` changed, as «قیمت فروش از ۲۰۰,۰۰۰ تومان به ۲۵۰,۰۰۰ تومان», read from
    the saved plan: a least profit may have raised the sale price past the one typed.

    Built with translations off, like Django's own change messages, so the
    history reads the same whichever language the operator had chosen.
    """
    with translation.override(None):
        return [
            f"{form.fields[name].label} از {_money(form.initial.get(name))} "
            f"به {_money(getattr(form.instance, name))}"
            for name in PRICE_FIELDS
            if form.initial.get(name) != getattr(form.instance, name)
        ]


def with_price_changes(
    message: list[dict[str, Any]], form: forms.ModelForm, *, inline: bool
) -> None:
    """Swap the bare price labels in Django's change message for old and new.

    Django's message names an inline's object and leaves the main form's
    entry unnamed, which is how the entry for `form` is found.
    """
    changes = price_changes(form)
    if not changes:
        return
    with translation.override(None):
        labels = {str(form.fields[name].label) for name in PRICE_FIELDS}
        target = str(form.instance) if inline else None
    for entry in message:
        changed = entry.get("changed", {})
        if "fields" in changed and changed.get("object") == target:
            changed["fields"] = [f for f in changed["fields"] if f not in labels] + changes


def typed_plans(formset: Any) -> list[forms.ModelForm]:
    """The forms of plans that this save wrote, new ones too."""
    new = [form for form in formset.extra_forms if form.instance.pk and form.has_changed()]
    return [*edited_plans(formset), *(form for form in new if form not in formset.deleted_forms)]


def edited_plans(formset: Any) -> list[forms.ModelForm]:
    """The forms of plans that existed before this save and were changed."""
    return [
        plan_form
        for plan_form in formset.initial_forms
        if plan_form.has_changed() and plan_form not in formset.deleted_forms
    ]


def warn_if_below_cost(request: HttpRequest, plan: Plan) -> None:
    loss = plan.cost_price - plan.effective_price
    if plan.is_available and loss > 0:
        messages.warning(
            request,
            gettext(
                "پلن «%(plan)s» زیر قیمت تأمین فروخته می‌شود و با هر فروش %(loss)s ضرر می‌کنید."
            )
            % {"plan": plan, "loss": panel_toman(loss)},
        )


# What a loss was agreed to at: another price takes the agreement back (supplier_watch).
SALE_TERMS = frozenset(
    {"sale_price", "min_profit", "promo_price", "promo_starts_at", "promo_ends_at"}
)
# From a plan that needs nobody to one that is not sold.
SUPPLY_FROM_THE_BEST = (
    supplier_watch.FROM_THE_FIRST,
    supplier_watch.FROM_A_BACKUP,
    supplier_watch.UNDECIDED,
    supplier_watch.STOPPED_FOR_LOSS,
    supplier_watch.OUT_OF_STOCK,
)


def settle_and_tell(
    request: HttpRequest,
    product_id: int,
    *,
    saved: Sequence[Plan],
    edited: Iterable[forms.ModelForm],
) -> None:
    """Give the plans of a saved product what their suppliers say of them as they are now, and say
    which are not sold, or have lost a supplier by this save. `saved` are the plans it wrote."""
    linked = Plan.objects.filter(
        pk__in=PlanSupplierLink.objects.filter(plan__product_id=product_id).values("plan")
    )
    states = PlanWatchState.objects.filter(plan__in=linked)
    was = dict(states.values_list("plan_id", "supply_state"))
    supplier_watch.settle_after_edit(
        product_id,
        repriced=[form.instance.pk for form in edited if SALE_TERMS & {*form.changed_data}],
    )
    for form in edited:
        if line := raised_line(form):
            messages.info(request, line)
    lines: dict[int, str] = {}
    for plan in with_supply(linked.order_by("sort_order", "id"), request):
        # One the operator does not sell has nothing to stop.
        if not plan.is_available:
            continue
        now = plan.watch_state.supply_state
        rank = SUPPLY_FROM_THE_BEST.index
        if plan.supplier_stock == 0 or rank(now) > rank(was.get(plan.pk, now)):
            if line := supply_line(request, plan):
                lines[plan.pk] = line
    if len(lines) == 1:
        messages.warning(request, *lines.values())
    elif lines:
        headline = gettext("%(count)s پلن این محصول را بررسی کنید.")
        count = {"count": to_panel_digits(len(lines))}
        messages.warning(request, reasons_message(headline % count, [*lines.values()]))
    for plan in saved:
        if plan.pk not in lines and cost_source(plan) is None:
            warn_if_below_cost(request, plan)


def raised_line(form: forms.ModelForm) -> str:
    """What the least profit has made of the prices just typed."""
    from apps.catalog import supplier_watch_admin

    if not {"cost_price", *SALE_TERMS} & {*form.changed_data}:
        return ""
    plan = Plan.objects.select_related("product").get(pk=form.instance.pk)
    typed, discount = form.cleaned_data.get("sale_price"), plan.promo_price
    if discount is not None and plan.promo_window_open_at(None):
        typed = discount
    price = plan.effective_price
    if typed is None or plan.min_profit is None or price <= typed:
        return ""
    text = gettext("قیمت سایت پلن «%(plan)s» %(price)s شد تا %(profit)s سود بماند.")
    if pricing.is_dearer_for_now(plan, price):
        text = f"{text} {supplier_watch_admin.passing_price_words()}"
    return text % {
        "plan": f"\u2068{plan}\u2069",
        "price": panel_toman(price),
        "profit": panel_toman(plan.min_profit),
    }


def supply_line(request: HttpRequest, plan: Plan) -> str:
    """What has become of a plan's sale, for the reader of this request. Who the supplier is
    belongs to the owner (ADR-0014); others hear what it means for them, or nothing."""
    from apps.catalog import supplier_watch_admin

    words = {"plan": f"\u2068{plan}\u2069", "cost": panel_toman(plan.cost_price)}
    if request.user.is_superuser:
        text, _tone = supplier_watch_admin.outcome(plan.pk)
        url = manage_supply_url(plan, request.path)
        return format_html(
            '{}: {} <a href="{}">{}</a>',
            gettext("پلن «%(plan)s»") % words,
            text,
            url,
            gettext("تأمین و سود پلن"),
        )
    state = plan.watch_state.supply_state
    if state == supplier_watch.STOPPED_FOR_LOSS and not (
        request.user.has_perm("catalog.add_plan") or request.user.has_perm("catalog.change_plan")
    ):
        # They read the cost nowhere else, and the price is not theirs to correct.
        text = gettext("فروش پلن «%(plan)s» متوقف است. به مدیر فروشگاه خبر بدهید.")
    elif state == supplier_watch.STOPPED_FOR_LOSS:
        text = gettext(
            "مشتری برای پلن «%(plan)s» کمتر از قیمت تأمین (%(cost)s) می‌پردازد و "
            "فروشش متوقف شد. قیمت یا تخفیف را درست کنید، یا به مدیر فروشگاه خبر "
            "بدهید."
        )
    elif plan.supplier_stock == 0:
        text = gettext("فروش پلن «%(plan)s» متوقف است، چون فعلاً تأمین‌کننده‌ای برای آن نداریم.")
    elif state == supplier_watch.UNDECIDED:
        text = gettext(
            "پلن «%(plan)s» عوض شد و مدیر فروشگاه باید دوباره تأمین‌کننده‌اش را "
            "تأیید کند. به او خبر بدهید."
        )
    else:
        return ""
    return text % words


class CategoryForm(KeepsNewerValues):
    class Meta:
        help_texts = {
            "sort_order": _("هرچه عدد کمتر باشد، دسته‌بندی در منو بالاتر می‌آید."),
        }


@admin.register(Category)
class CategoryAdmin(
    CategoryDeleteMixin, ListPageMixin, ReturnToAdminMixin, CalmFormMixin, PreviewAdminMixin
):
    form = CategoryForm
    list_display = ["name", "slug", "product_count"]
    list_before_template = "admin/list_note.html"
    list_note = _("ترتیب دسته‌بندی‌ها را با کشیدن ردیف‌ها عوض کنید و «ذخیره» را بزنید.")
    # Dragged like specs and plans, where the number box was a full-width
    # input with no label of its own. Unfold adds the hidden field.
    ordering_field = "sort_order"
    hide_ordering_field = True
    # The drag is the order. With the model's name tiebreak the header
    # showed a Latin «2», the sort priority of the name column.
    ordering = ["sort_order"]
    # The whole order on one page: a page of it cannot be dragged past its own end.
    list_per_page = 200
    search_fields = ["name"]
    search_help_text = _("نام دسته‌بندی")
    empty_text = _(
        "هر محصول باید دسته‌بندی داشته باشد. اولین دسته‌بندی را اضافه کنید تا در "
        "منوی فروشگاه هم بیاید."
    )
    # `intro_html` is off the form: 0020 converted it into `intro`, and the
    # column stays only so that migration can be reversed.
    fieldsets = [
        (_("مشخصات اصلی"), {"fields": [("name", "slug")], "classes": ["section-basics"]}),
        (
            _("متن صفحه"),
            {"fields": ["description", "intro"], "classes": ["section-description"]},
        ),
        (
            _("ظاهر در سایت"),
            {
                "fields": [("icon", "tone", "art"), "sort_order"],
                "classes": ["section-media"],
            },
        ),
        (
            _("نمایش در نتایج جستجو"),
            {"fields": ["seo_title", "seo_description"], "classes": ["section-seo", "folded"]},
        ),
    ]

    def get_queryset(self, request: HttpRequest) -> QuerySet[Category]:
        return super().get_queryset(request).annotate(product_count=category_product_count())

    @admin.display(description=_("تعداد محصول"))
    def product_count(self, obj: Category) -> str:
        return to_panel_digits(obj.product_count)  # type: ignore[attr-defined]


class ProductList(PanelChangeList):
    """The rows «موارد ناقص» reads. Only the list loads them all: a form that saved a new spec
    would otherwise judge the product by the specs it had before."""

    def get_queryset(self, *args: Any, **kwargs: Any) -> QuerySet[Any]:
        rows: QuerySet[Any] = super().get_queryset(*args, **kwargs)
        return rows.prefetch_related("specs", "sections", "questions")


@admin.register(Product)
class ProductAdmin(
    ReadableHistoryMixin,
    ProductDeleteMixin,
    HideLinkRows,
    ListPageMixin,
    ReturnToAdminMixin,
    CalmFormMixin,
    PreviewAdminMixin,
):
    list_display = [
        "product",
        "status_label",
        "price_range",
        "facts_checked",
        "updated",
    ]
    # Warranty and delivery type are not columns, so these are how to find them.
    list_filter = ["status", "category", WarrantyFilter, "delivery_type", StaleFactsFilter]
    main_filters = ("status__exact", "category__id__exact", SupplierFilter.parameter_name)
    empty_text = _(
        "محصول جدید اول «پیش‌نویس» است و مشتری آن را نمی‌بیند. هر وقت آماده شد، منتشرش کنید."
    )
    actions = ["publish", "unpublish", "move_category", "copy_sections", "delete_selected"]
    form = ProductForm
    # Only switches the search box on: get_search_results asks the shop's own
    # search, which ignores these fields.
    search_fields = ["name"]
    search_help_text = _("نام محصول")
    list_select_related = ["category"]
    inlines = [ProductSpecInline, PlanInline, ProductSectionInline, ProductQuestionInline]
    # The product form is long enough to lose work in. The browser asks before
    # a half-finished product is abandoned.
    warn_unsaved_form = True

    # The steps of the work, done and missing, beside the form.
    change_form_before_template = "admin/catalog/product/readiness.html"
    # The order the work happens in: what it is, what it sells for, how it is delivered,
    # what the page says, and what helps it be found.
    form_order = (
        "section-basics",
        "plans-group",
        "section-delivery",
        "section-description",
        "section-terms",
        "specs-group",
        "sections-group",
        "questions-group",
        "section-media",
        "section-aliases",
        "section-seo",
    )
    fieldsets = [
        (
            _("مشخصات اصلی"),
            {
                "fields": [("name", "slug"), ("category", "status"), "additional_categories"],
                "classes": ["section-basics"],
            },
        ),
        (
            _("تحویل و گارانتی"),
            {
                "fields": [
                    ("delivery_type", "delivery_hours"),
                    ("warranty", "renewable"),
                    "important_note",
                    "delivery_note",
                    "delivery_template",
                ],
                "classes": ["section-delivery"],
            },
        ),
        (
            _("توضیحات محصول"),
            {
                "fields": ["short_description", "card_tags", "usage_notes"],
                "classes": ["section-description"],
            },
        ),
        (
            _("شرایط و بررسی اطلاعات"),
            {
                "fields": [
                    "refund_note",
                    ("time_sensitive", "facts_checked_on"),
                    "sources",
                ],
                "classes": ["section-terms", "folded"],
            },
        ),
        (
            _("تصویر و رنگ"),
            {
                "fields": ["image", "brand_colour", "official_price_image"],
                "classes": ["section-media"],
            },
        ),
        (_("نام‌های جستجو"), {"fields": ["aliases"], "classes": ["section-aliases", "folded"]}),
        (
            _("نمایش در نتایج جستجو"),
            {"fields": ["seo_title", "seo_description"], "classes": ["section-seo", "folded"]},
        ),
    ]

    def get_urls(self) -> Any:
        from apps.catalog.supplier_admin import (
            supplier_avatar_view,
            supplier_catalog_view,
            supplier_changes_view,
            supplier_delete_view,
            supplier_directory_view,
            supplier_refresh_all_view,
            supplier_refresh_one_view,
            supplier_retry_failed_view,
            supplier_shared_rate_view,
            supplier_status_view,
        )
        from apps.catalog.supplier_offers_admin import supplier_offer_view, supplier_offers_view
        from apps.catalog.supplier_watch_admin import (
            supplier_watch_alert_ack_view,
            supplier_watch_alert_retry_view,
            supplier_watch_alerts_ack_view,
            supplier_watch_link_create_view,
            supplier_watch_link_move_view,
            supplier_watch_link_primary_view,
            supplier_watch_link_remove_view,
            supplier_watch_link_verify_view,
            supplier_watch_overview_view,
            supplier_watch_plan_approve_view,
            supplier_watch_plan_view,
            supplier_watch_settings_view,
        )

        return [
            path(
                "supplier/",
                self.admin_site.admin_view(lambda request: supplier_directory_view(self, request)),
                name="catalog_product_supplier",
            ),
            path(
                "supplier/<slug:supplier_key>/avatar/",
                self.admin_site.admin_view(
                    lambda request, supplier_key: supplier_avatar_view(
                        self, request, supplier_key=supplier_key
                    )
                ),
                name="catalog_product_supplier_avatar",
            ),
            path(
                "supplier/<slug:supplier_key>/refresh/",
                self.admin_site.admin_view(
                    lambda request, supplier_key: supplier_refresh_one_view(
                        self, request, supplier_key=supplier_key
                    )
                ),
                name="catalog_product_supplier_refresh_one",
            ),
            path(
                "supplier/<slug:supplier_key>/delete/",
                self.admin_site.admin_view(
                    lambda request, supplier_key: supplier_delete_view(
                        self, request, supplier_key=supplier_key
                    )
                ),
                name="catalog_product_supplier_delete",
            ),
            path(
                "supplier/<slug:supplier_key>/",
                self.admin_site.admin_view(
                    lambda request, supplier_key: supplier_catalog_view(
                        self, request, supplier_key=supplier_key
                    )
                ),
                name="catalog_product_supplier_detail",
            ),
            path(
                "suppliers/offers/",
                self.admin_site.admin_view(lambda request: supplier_offers_view(self, request)),
                name="catalog_product_supplier_offers",
            ),
            path(
                "suppliers/offers/<int:item_id>/",
                self.admin_site.admin_view(
                    lambda request, item_id: supplier_offer_view(self, request, item_id=item_id)
                ),
                name="catalog_product_supplier_offer",
            ),
            path(
                "suppliers/changes/",
                self.admin_site.admin_view(lambda request: supplier_changes_view(self, request)),
                name="catalog_product_supplier_changes",
            ),
            path(
                "suppliers/refresh-all/",
                self.admin_site.admin_view(
                    lambda request: supplier_refresh_all_view(self, request)
                ),
                name="catalog_product_supplier_refresh_all",
            ),
            path(
                "suppliers/retry-failed/",
                self.admin_site.admin_view(
                    lambda request: supplier_retry_failed_view(self, request)
                ),
                name="catalog_product_supplier_retry_failed",
            ),
            path(
                "suppliers/rate/",
                self.admin_site.admin_view(
                    lambda request: supplier_shared_rate_view(self, request)
                ),
                name="catalog_product_supplier_rate",
            ),
            path(
                "suppliers/status/",
                self.admin_site.admin_view(lambda request: supplier_status_view(self, request)),
                name="catalog_product_supplier_status",
            ),
            path(
                "suppliers/watch/",
                self.admin_site.admin_view(
                    lambda request: supplier_watch_overview_view(self, request)
                ),
                name="catalog_product_supplier_watch",
            ),
            path(
                "suppliers/watch/settings/",
                self.admin_site.admin_view(
                    lambda request: supplier_watch_settings_view(self, request)
                ),
                name="catalog_product_supplier_watch_settings",
            ),
            path(
                "suppliers/watch/link/",
                self.admin_site.admin_view(
                    lambda request: supplier_watch_link_create_view(self, request)
                ),
                name="catalog_product_supplier_watch_link_create",
            ),
            path(
                "suppliers/watch/plan/<int:plan_id>/approve/",
                self.admin_site.admin_view(
                    lambda request, plan_id: supplier_watch_plan_approve_view(
                        self, request, plan_id=plan_id
                    )
                ),
                name="catalog_product_supplier_watch_plan_approve",
            ),
            path(
                "suppliers/watch/plan/<int:plan_id>/",
                self.admin_site.admin_view(
                    lambda request, plan_id: supplier_watch_plan_view(
                        self, request, plan_id=plan_id
                    )
                ),
                name="catalog_product_supplier_watch_plan",
            ),
            path(
                "suppliers/watch/link/<int:link_id>/verify/",
                self.admin_site.admin_view(
                    lambda request, link_id: supplier_watch_link_verify_view(
                        self, request, link_id=link_id
                    )
                ),
                name="catalog_product_supplier_watch_link_verify",
            ),
            path(
                "suppliers/watch/link/<int:link_id>/primary/",
                self.admin_site.admin_view(
                    lambda request, link_id: supplier_watch_link_primary_view(
                        self, request, link_id=link_id
                    )
                ),
                name="catalog_product_supplier_watch_link_primary",
            ),
            path(
                "suppliers/watch/link/<int:link_id>/move/",
                self.admin_site.admin_view(
                    lambda request, link_id: supplier_watch_link_move_view(
                        self, request, link_id=link_id
                    )
                ),
                name="catalog_product_supplier_watch_link_move",
            ),
            path(
                "suppliers/watch/link/<int:link_id>/remove/",
                self.admin_site.admin_view(
                    lambda request, link_id: supplier_watch_link_remove_view(
                        self, request, link_id=link_id
                    )
                ),
                name="catalog_product_supplier_watch_link_remove",
            ),
            path(
                "suppliers/watch/alerts/ack/",
                self.admin_site.admin_view(
                    lambda request: supplier_watch_alerts_ack_view(self, request)
                ),
                name="catalog_product_supplier_watch_alerts_ack",
            ),
            path(
                "suppliers/watch/alert/<int:alert_id>/ack/",
                self.admin_site.admin_view(
                    lambda request, alert_id: supplier_watch_alert_ack_view(
                        self, request, alert_id=alert_id
                    )
                ),
                name="catalog_product_supplier_watch_alert_ack",
            ),
            path(
                "suppliers/watch/alert/<int:alert_id>/retry/",
                self.admin_site.admin_view(
                    lambda request, alert_id: supplier_watch_alert_retry_view(
                        self, request, alert_id=alert_id
                    )
                ),
                name="catalog_product_supplier_watch_alert_retry",
            ),
            path(
                "<path:object_id>/saved/",
                self.admin_site.admin_view(self.saved_page),
                name="catalog_product_saved",
            ),
            *super().get_urls(),
        ]

    def response_add(
        self, request: HttpRequest, obj: Product, post_url_continue: str | None = None
    ) -> HttpResponse:
        if not {"_addanother", "_popup"} & request.POST.keys() and not read_return_to(request):
            request.product_saved = self._added(obj)  # type: ignore[attr-defined]
        return super().response_add(request, obj, post_url_continue)

    def response_post_save_add(self, request: HttpRequest, obj: Product) -> HttpResponse:
        """A new product opens on its own page, where its steps say what is left. The list opened
        on its first page in alphabetical order, where the new row usually was not."""
        if read_return_to(request) or not self.has_view_or_change_permission(request, obj):
            return super().response_post_save_add(request, obj)
        return HttpResponseRedirect(reverse("admin:catalog_product_change", args=[obj.pk]))

    def message_user(
        self,
        request: HttpRequest,
        message: Any,
        level: int | str = messages.INFO,
        extra_tags: str = "",
        fail_silently: bool = False,
    ) -> None:
        """Django's sentence after a save, or this shop's where the save did more than store:
        put a product on sale, took it down, or made a new one."""
        said = getattr(request, "product_saved", "")
        if said:
            request.product_saved = ""  # type: ignore[attr-defined]
        super().message_user(request, said or message, level, extra_tags, fail_silently)

    @staticmethod
    def _added(obj: Product) -> str:
        words = {"name": f"\u2068{obj.name}\u2069"}
        added = gettext("محصول «%(name)s» اضافه شد.") % words
        missing = len(obj.publish_findings()) if obj.status == Product.Status.DRAFT else 0
        if not missing:
            return added
        rest = ngettext(
            "برای انتشار، %(count)s مورد دیگر را کامل کنید. فهرستش در همین صفحه است.",
            "برای انتشار، %(count)s مورد دیگر را کامل کنید. فهرستش در همین صفحه است.",
            missing,
        )
        return f"{added} {rest % {'count': to_panel_digits(missing)}}"

    @staticmethod
    def _moved(obj: Product, *, was: Any) -> str | SafeString:
        words = {"name": f"\u2068{obj.name}\u2069"}
        if obj.status == Product.Status.ACTIVE:
            return format_html(
                '{} <a href="{}">{}</a>',
                gettext("محصول «%(name)s» منتشر شد.") % words,
                obj.get_absolute_url(),
                gettext("مشاهده در سایت"),
            )
        if obj.status == Product.Status.UNAVAILABLE:
            # Read again: this save may have written the rows its page waited for.
            if problems := Product.objects.get(pk=obj.pk).page_problems():
                headline = gettext(
                    "محصول «%(name)s» ناموجود شد، ولی مشتری صفحه‌اش را نمی‌بیند. برای باز "
                    "شدن صفحه، موارد زیر را کامل کنید."
                )
                return reasons_message(headline % words, problems)
            return (
                gettext(
                    "محصول «%(name)s» ناموجود شد. مشتری صفحه‌اش را می‌بیند، ولی نمی‌تواند بخرد."
                )
                % words
            )
        if was in {Product.Status.ACTIVE, Product.Status.UNAVAILABLE}:
            return gettext("محصول «%(name)s» از فروشگاه برداشته شد.") % words
        return ""

    def saved_page(self, request: HttpRequest, object_id: str) -> HttpResponse:
        """The saved product as its page shows it: a draft's preview, at the panel's
        address, since the shop never signs in an operator."""
        obj = self.get_object(request, object_id)
        if obj is None:
            raise Http404
        if not self.has_view_permission(request, obj):
            raise PermissionDenied
        # The panel may be in English; the page is the shop's.
        with translation.override(settings.LANGUAGE_CODE):
            return product_page(request, obj.slug, draft=True)

    def view_on_site(self, obj: Product) -> str:
        # The stored status, not one a refused save left on the instance.
        if obj.is_live_in_db():
            return obj.get_absolute_url()
        return reverse("admin:catalog_product_saved", args=[obj.pk])

    @display(description=_("محصول"), header=True, ordering="name")
    def product(self, obj: Product) -> list[Any]:
        """Mark, name, department and address in one column.

        The mark is how a Persian shopper, and the operator, finds a product first. The
        address is there because two products can have one name. The parts are the ones
        display_header.html draws; the picture is its address, since a file handed over
        whole became `file:///…` and the column of marks was empty.

        A list with no room for the status and price columns shows the same facts under the
        name, and only then (admin-lists.css).
        """
        mark = obj.image.url if obj.image else ""
        badge = render_to_string(
            "unfold/helpers/label.html",
            {"text": obj.get_status_display(), "type": STATUS_VARIANTS.get(obj.status)},
        )
        under = format_html(
            '<span class="row-facts"><span>{}</span><bdi>{}</bdi>'
            '<span class="cell-note">{}</span></span><span class="panel-narrow">{}{}</span>',
            obj.category.name,
            obj.slug,
            price_note(obj),
            badge,
            price_range(obj.available_plans()),
        )
        return [format_html("<bdi>{}</bdi>", obj.name), under, obj.name[:1], mark]

    @display(description=_("وضعیت"), ordering="status", label=STATUS_VARIANTS)
    def status_label(self, obj: Product) -> tuple[str, str]:
        """Draft and unavailable are the two states that cost money when they
        go unnoticed — one hides a product that should be selling, the other
        advertises one that cannot be delivered. A coloured badge is read at a
        glance where a word in a column is not."""
        return obj.status, obj.get_status_display()

    # Django's own bulk actions rather than Unfold's row buttons. Unfold
    # renders a row action as a plain link, so the handler changes state on a
    # GET: an <img src="…/unpublish/"> on any page the operator visits while
    # signed in would take a product off the shop. Django's actions POST with
    # a CSRF token and enforce `permissions` for free, and publishing several
    # products at once is the commoner job anyway.
    @admin.action(description=_("انتشار"), permissions=["change"])
    @transaction.atomic
    def publish(self, request: HttpRequest, queryset: QuerySet[Product]) -> None:
        """Publish each selected product the publishing rule allows, and name
        every reason for each one it does not."""
        ready = []
        # A save from outside at this moment comes before all of this, or after it.
        list(Product.objects.select_for_update().filter(pk__in=queryset.values("pk")))
        drafts = queryset.exclude(status=Product.Status.ACTIVE).prefetch_related(
            "specs", "plans", "sections", "questions"
        )
        for product in drafts:
            problems = (
                [str(SEE_IT_FIRST)] if product.outside_saved_at else product.publish_problems()
            )
            if problems:
                headline = gettext("«%(product)s» منتشر نشد.") % {
                    "product": f"\u2068{product}\u2069"
                }
                messages.error(request, reasons_message(headline, problems))
            else:
                ready.append(product.pk)
        # When every product was refused, the reasons are the whole answer: a
        # green «۰ محصول فعال شد.» under them read as if one had gone through.
        if ready or not drafts:
            self._set_status(request, queryset.filter(pk__in=ready), Product.Status.ACTIVE)

    @admin.action(description=_("برداشتن از سایت"), permissions=["change"])
    def unpublish(self, request: HttpRequest, queryset: QuerySet[Product]) -> None:
        """Take the selected products down, and name what each one lacks
        before the publishing rule lets it back up: a live product is exempt
        from the rule only while it stays live (ADR-0028)."""
        taken = list(
            queryset.exclude(status=Product.Status.DRAFT).prefetch_related(
                "specs", "plans", "sections", "questions"
            )
        )
        self._set_status(request, queryset, Product.Status.DRAFT)
        for product in taken:
            if problems := product.publish_problems():
                headline = gettext(
                    "برای انتشار دوباره‌ی «%(product)s»، موارد زیر را کامل کنید."
                ) % {"product": f"\u2068{product}\u2069"}
                messages.info(request, reasons_message(headline, problems))

    @admin.action(description=_("تغییر دسته‌بندی اصلی"), permissions=["change"])
    def move_category(
        self, request: HttpRequest, queryset: QuerySet[Product]
    ) -> TemplateResponse | None:
        """Ask for the category, then make it the main one of each product selected: a category
        is deleted only once no product has it as its main one."""
        form = MoveCategoryForm(request.POST if "category" in request.POST else None)
        if not form.is_valid():
            context = {
                **self.admin_site.each_context(request),
                "title": _("تغییر دسته‌بندی اصلی"),
                "form": form,
                "products": queryset,
                "opts": self.model._meta,
            }
            return TemplateResponse(request, "admin/catalog/product/move_category.html", context)
        category = form.cleaned_data["category"]
        with transaction.atomic(), translation.override(None):
            label = Product._meta.get_field("category").verbose_name
            rows = Product.objects.filter(pk__in=[row.pk for row in queryset])
            moving = list(
                rows.exclude(category=category)
                .select_related("category")
                .select_for_update(of=("self",))
                .order_by("pk")
            )
            for product in moving:
                change = f"{label} از «{product.category}» به «{category}»"
                product.category = category
                product.save(update_fields=["category", "updated_at"])
                # The main one is not repeated among the others.
                product.additional_categories.remove(category)
                self.log_change(request, product, [{"changed": {"fields": [change]}}])
        text = gettext("دسته‌بندی اصلی %(count)s محصول «%(category)s» شد.")
        names = {"count": to_panel_digits(len(moving)), "category": f"\u2068{category}\u2069"}
        messages.success(request, text % names)
        return None

    def has_copy_sections_permission(self, request: HttpRequest) -> bool:
        return self.has_change_permission(request) and request.user.has_perm(
            "catalog.add_productsection"
        )

    @admin.action(description=_("کپی بخش‌ها از محصول دیگر"), permissions=["copy_sections"])
    def copy_sections(
        self, request: HttpRequest, queryset: QuerySet[Product]
    ) -> TemplateResponse | None:
        """Ask which product to copy from, then add its sections to each one
        selected. The question is a page of its own, posted like the action.

        Never onto a live product: the copies are written straight to the
        page, past the publishing rule, and a draft's sections carry the
        placeholders it is waiting on.
        """
        targets = []
        for target in queryset:
            if target.status != Product.Status.ACTIVE:
                targets.append(target)
                continue
            messages.error(
                request,
                gettext(
                    "محصول «%(target)s» منتشر شده است. برای کپی کردن بخش‌ها، اول آن "
                    "را از سایت بردارید."
                )
                % {"target": f"\u2068{target}\u2069"},
            )
        if not targets:
            return None
        form = CopySectionsForm(request.POST if "source" in request.POST else None, targets=targets)
        if not form.is_valid():
            context = {
                **self.admin_site.each_context(request),
                "title": _("کپی بخش‌ها از محصول دیگر"),
                "form": form,
                "targets": targets,
                "opts": self.model._meta,
            }
            return TemplateResponse(request, "admin/catalog/product/copy_sections.html", context)
        source = form.cleaned_data["source"]
        notices = []
        with transaction.atomic():
            for target in targets:
                copies, skipped = copy_sections_onto(source, target)
                with translation.override(None):
                    kind = str(ProductSection._meta.verbose_name)
                    added = [{"added": {"name": kind, "object": str(copy)}} for copy in copies]
                self.log_change(request, target, added)
                names = {
                    "count": to_panel_digits(len(copies)),
                    "source": f"\u2068{source}\u2069",
                    "target": f"\u2068{target}\u2069",
                }
                message = gettext("%(count)s بخش از «%(source)s» به «%(target)s» کپی شد.") % names
                if skipped:
                    message += " " + gettext(
                        "محصول «%(target)s» خودش بخش «پیش از خرید» دارد، برای همین "
                        "این بخش کپی نشد. متنش را همان‌جا ویرایش کنید."
                    ) % {"target": names["target"]}
                notices.append(message)
        for message in notices:
            messages.success(request, message)
        return None

    @transaction.atomic
    def _set_status(
        self, request: HttpRequest, queryset: QuerySet[Product], status: Product.Status
    ) -> None:
        """Change the status and write it into each product's history, so the
        history page says who published or withdrew a product, and when."""
        changing = list(queryset.exclude(status=status))
        Product.objects.filter(pk__in=[p.pk for p in changing]).update(
            status=status, updated_at=timezone.now()
        )
        with translation.override(None):
            label = Product._meta.get_field("status").verbose_name
            for product in changing:
                old = Product.Status(product.status).label
                change = f"{label} از «{old}» به «{status.label}»"
                self.log_change(request, product, [{"changed": {"fields": [change]}}])
        done = (
            gettext("%(count)s محصول منتشر شد.")
            if status == Product.Status.ACTIVE
            else gettext("%(count)s محصول از سایت برداشته شد.")
        )
        messages.success(request, done % {"count": to_panel_digits(len(changing))})

    @admin.display(description=_("قیمت و پلن‌ها"))
    def price_range(self, obj: Product) -> SafeString:
        return format_html(
            '{}<span class="cell-note">{}</span>',
            price_range(obj.available_plans()),
            price_note(obj),
        )

    @admin.display(description=_("بررسی اطلاعات"), ordering="facts_checked_on")
    def facts_checked(self, obj: Product) -> str:
        if obj.facts_checked_on is None:
            return NOTHING
        return format_html('<span class="panel-date">{}</span>', panel_jalali(obj.facts_checked_on))

    @admin.display(description=_("آخرین ویرایش"), ordering="updated_at")
    def updated(self, obj: Product) -> str:
        """Jalali, like every other date this shop shows. The admin was
        printing «۱۸ اکتبر ۲۰۲۶» at an operator who works in Mehr and Aban —
        a Gregorian month name is a date they have to convert in their head."""
        return format_html('<span class="panel-date">{}</span>', panel_jalali(obj.updated_at))

    def get_deleted_objects(self, objs: Any, request: HttpRequest) -> Any:
        if request.method == "POST":
            ids = [obj.pk for obj in objs]
            list(Product.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
            list(Plan.objects.select_for_update().filter(product_id__in=ids).order_by("pk"))
        return super().get_deleted_objects(objs, request)

    @admin.action(permissions=["delete"], description=_("حذف محصولات انتخاب‌شده"))
    def delete_selected(self, request: HttpRequest, queryset: QuerySet[Product]) -> Any:
        # Django's bulk action otherwise checks protection before its transaction.
        with transaction.atomic():
            return delete_selected(self, request, queryset)

    def get_list_display(self, request: HttpRequest) -> Any:
        """The columns whose links lead back to this list, with its filters and page."""

        @admin.display(description=_("موارد ناقص"))
        def missing(obj: Product) -> SafeString:
            return missing_cell(obj, row_change_url(self, request, obj.pk))

        columns = [*super().get_list_display(request)]
        if request.user.is_superuser:
            columns.insert(-2, supply_column(product_supply, request))
        columns.insert(-2, missing)
        return columns

    def get_list_filter(self, request: HttpRequest) -> Any:
        filters = [*super().get_list_filter(request)]
        return [*filters, SupplierFilter] if request.user.is_superuser else filters

    def get_changelist(self, request: HttpRequest, **kwargs: Any) -> type[PanelChangeList]:
        return ProductList

    def get_queryset(self, request: Any) -> Any:
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            plans = with_supply(Plan.objects.order_by("sort_order", "id"), request)
            return qs.prefetch_related(Prefetch("plans", queryset=plans))
        return qs.prefetch_related("plans")

    def get_object(
        self, request: HttpRequest, object_id: str, from_field: str | None = None
    ) -> Any:
        product: Any = super().get_object(request, object_id, from_field)
        if product is not None:
            product.stored_status = product.status
        return product

    def get_readonly_fields(self, request: HttpRequest, obj: Product | None = None) -> Any:
        """The link is fixed once the product has been published, not once that was asked for.

        A refused «منتشرشده» leaves its status on the object. The box of the link then left the
        form, and the next save made a new link from the name, over the one that was typed.
        """
        fields = super().get_readonly_fields(request, obj)
        if obj is None or getattr(obj, "stored_status", obj.status) == Product.Status.DRAFT:
            return fields
        return [*fields, "slug"]

    def get_form(self, request: Any, obj: Any = None, change: bool = False, **kwargs: Any) -> Any:
        if request.method == "POST" and obj and connection.in_atomic_block:
            Product.objects.select_for_update().get(pk=obj.pk)
            # Checkout locks products before plans, each group in primary-key order.
            list(
                Plan.objects.select_for_update()
                .filter(product=obj)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
        form = super().get_form(request, obj, change=change, **kwargs)
        on_page = self.get_inline_instances(request, obj)
        changeable = {
            inline.model for inline in on_page if inline.has_change_permission(request, obj)
        }
        inlines = self.get_inlines(request, obj)
        form.unseen = [inline.model for inline in inlines if inline.model not in changeable]
        form.plans_on_page = any(inline.model is Plan for inline in on_page)
        if "brand_colour" in form.base_fields:
            field = form.base_fields["brand_colour"]
            field.widget = BrandColourWidget(obj, attrs=field.widget.attrs)
        if "status" in form.base_fields:
            form.base_fields["status"].help_text = status_meaning()
        without_deleting(form, "category")
        if "additional_categories" in form.base_fields:
            # The menu beside «دسته‌بندی اصلی» opens and adds categories already.
            field = form.base_fields["additional_categories"]
            boxes = getattr(field.widget, "widget", field.widget)
            boxes.choices = field.widget.choices
            field.widget = boxes
        return form

    def get_formsets_with_inlines(self, request: HttpRequest, obj: Any = None) -> Any:
        for formset, inline in super().get_formsets_with_inlines(request, obj):
            formset.only_shown = not inline.has_change_permission(request, obj)
            yield formset, inline

    def render_change_form(
        self,
        request: HttpRequest,
        context: dict[str, Any],
        add: bool = False,
        change: bool = False,
        form_url: str = "",
        obj: Product | None = None,
    ) -> Any:
        """The steps beside the form (readiness.html), over the form's own answers."""
        if add and not read_return_to(request):
            # «Save» already stays on the new product's page.
            context["show_save_and_continue"] = False
        form = context["adminform"].form
        formsets = [inline.formset for inline in context["inline_admin_formsets"]]
        context["guide"] = build_guide(request, obj, form, formsets)
        context["spec_titles"] = (
            ProductSpec.objects.order_by("title").values_list("title", flat=True).distinct()[:200]
        )
        return super().render_change_form(request, context, add, change, form_url, obj)

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[Product], search_term: str
    ) -> tuple[QuerySet[Product], bool]:
        """The shop's search, so a spelling the storefront understands finds
        the product here too: Arabic-keyboard letters, half-spaces, the
        operator's own aliases and near misses."""
        if not search_term.strip():
            return queryset, False
        # The storefront's cap, before the trigram fallback runs on it.
        matches = Product.objects.search(search_term.strip()[:100]).values("pk")
        return queryset.filter(pk__in=matches), False

    def palette_search_result(
        self, request: HttpRequest, obj: Product, kind: str
    ) -> PanelSearchResult:
        """The state tells a draft from the product of the same name that is on sale."""
        return PanelSearchResult(
            title=obj.name,
            description=panel_join((kind, obj.get_status_display())),
            link=reverse("admin:catalog_product_change", args=[obj.pk]),
            icon="inventory_2",
        )

    def formfield_for_dbfield(self, db_field: Any, request: HttpRequest, **kwargs: Any) -> Any:
        if db_field.name == "sources":
            # A few addresses, not prose: the default box is ten lines tall.
            kwargs["widget"] = UnfoldAdminTextareaWidget(attrs={"rows": 4})
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def formfield_for_choice_field(self, db_field: Any, request: HttpRequest, **kwargs: Any) -> Any:
        if db_field.name == "delivery_type":
            # Unfold offers a blank only on blank=True fields, so a new product
            # arrived with «اکانت آماده» selected, a promise nobody made.
            # The blank is still refused on save: the field is required.
            kwargs["choices"] = db_field.get_choices(
                include_blank=True, blank_choice=[("", _("Select value"))]
            )
        return super().formfield_for_choice_field(db_field, request, **kwargs)

    def construct_change_message(
        self, request: HttpRequest, form: Any, formsets: Any, add: bool = False
    ) -> list[dict[str, Any]]:
        message = super().construct_change_message(request, form, formsets, add)
        for formset in formsets or []:
            if formset.model is Plan:
                for plan_form in edited_plans(formset):
                    with_price_changes(message, plan_form, inline=True)
        return message

    def save_formset(self, request: HttpRequest, form: Any, formset: Any, change: bool) -> None:
        if formset.model is not Plan:
            super().save_formset(request, form, formset, change)
            return
        going = [row.instance.pk for row in getattr(formset, "deleted_forms", ())]
        left = cart_loss(gettext("پلن حذف‌شده از سبد خرید %(count)s مشتری هم برداشته شد."), going)
        super().save_formset(request, form, formset, change)
        for text in left:
            messages.info(request, text)
        for plan_form in edited_plans(formset):
            if changes := price_changes(plan_form):
                # The plan's own history, beside the product's.
                self.log_change(request, plan_form.instance, [{"changed": {"fields": changes}}])

    def save_related(self, request: HttpRequest, form: Any, formsets: Any, change: bool) -> None:
        super().save_related(request, form, formsets, change)
        plans = [formset for formset in formsets if formset.model is Plan]
        settle_and_tell(
            request,
            form.instance.pk,
            saved=[
                plan
                for formset in plans
                for plan in (*formset.new_objects, *(row for row, _ in formset.changed_objects))
            ],
            edited=[plan_form for formset in plans for plan_form in typed_plans(formset)],
        )
        if change and "status" in form.changed_data:
            request.product_saved = self._moved(  # type: ignore[attr-defined]
                form.instance, was=form.initial.get("status")
            )


TONE_GRAPHITE = _("زغالی")


class BannerForm(KeepsNewerValues):
    class Meta:
        widgets = {"target": UnfoldAdminTextInputWidget(attrs={"dir": "ltr"})}
        help_texts = {
            "starts_at": _("ساعت به وقت تهران است."),
            "ends_at": _(
                "ساعت به وقت تهران است. اگر می‌خواهید بنر همین حالا برداشته شود، «امروز» و بعد "
                "«اکنون» را بزنید."
            ),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        ends_the_day(self, "ends_at")
        # What the upload checks demand, said before the file is chosen. The
        # model's own help_text stays, so a field's second sentence is kept. A page that is only
        # read has none of these fields.
        for name in {"phone_image", "desktop_image"} & self.fields.keys():
            spec = cast(Any, Banner._meta.get_field(name))
            demand = gettext(
                "PNG،\u200f JPEG یا WebP، دست‌کم %(width)s در %(height)s پیکسل، "
                "با نسبت %(ratio)s به ۱."
            ) % {
                "width": to_panel_digits(spec.width),
                "height": to_panel_digits(spec.height),
                "ratio": to_panel_digits(spec.width // spec.height),
            }
            self.fields[name].help_text = f"{demand} {self.fields[name].help_text}".strip()
        # The model spells it ذغالی (and a changed choice label is a migration);
        # the category's tone is زغالی, and one shop spells a colour one way.
        if "tone" in self.fields:
            cast(Any, self.fields["tone"]).choices = [
                (value, TONE_GRAPHITE if value == Banner.Tone.GRAPHITE else label)
                for value, label in Banner.Tone.choices
            ]


@admin.register(Banner)
class BannerAdmin(BannerDeleteMixin, ListPageMixin, ReturnToAdminMixin, CalmFormMixin):
    form = BannerForm
    list_display = ("headline", "state", "placement", "tone_name", "starts", "ends")
    list_before_template = "admin/list_note.html"
    list_note = _(
        "در هر جایگاه فقط یک بنر دیده می‌شود. اگر دو بنر هم‌زمان باشد، بنری که دیرتر "
        "شروع شده دیده می‌شود."
    )
    list_note_is_fact = True
    empty_text = _("بنر پیامی کوتاه با تصویر و لینک است که در صفحه‌ی اول فروشگاه دیده می‌شود.")
    readonly_fields = ("art_preview",)
    fieldsets = (
        (_("جایگاه و رنگ"), {"fields": [("placement", "tone")]}),
        (
            _("متن"),
            {
                "fields": [
                    ("label", "label_highlight"),
                    "subtitle",
                    ("action_label", "target"),
                ]
            },
        ),
        (_("زمان نمایش"), {"fields": [("starts_at", "ends_at")]}),
        (
            _("تصویرها"),
            {"fields": [("phone_image", "desktop_image"), "image_alt", "art_preview"]},
        ),
    )
    actions = None

    def get_fieldsets(self, request: HttpRequest, obj: Banner | None = None) -> Any:
        if obj:
            return self.fieldsets
        # A new banner has no images yet, and the row would read «-».
        return [
            (
                heading,
                {**opts, "fields": [name for name in opts["fields"] if name != "art_preview"]},
            )
            for heading, opts in cast(Any, self.fieldsets)
        ]

    @admin.display(description=_("متن بنر"), ordering="label")
    def headline(self, obj: Banner) -> SafeString:
        return isolate_latin(obj.label)

    @admin.display(description=_("رنگ‌بندی"), ordering="tone")
    def tone_name(self, obj: Banner) -> str:
        return str(TONE_GRAPHITE) if obj.tone == Banner.Tone.GRAPHITE else obj.get_tone_display()

    def get_queryset(self, request: HttpRequest) -> QuerySet[Banner]:
        now = timezone.now()
        showing = Banner.scheduled(now).filter(placement=OuterRef("placement")).values("pk")[:1]
        return (
            super()
            .get_queryset(request)
            .annotate(
                banner_status=Case(
                    When(starts_at__gt=now, then=Value(0)),
                    When(pk=Subquery(showing), then=Value(1)),
                    When(ends_at__gt=now, then=Value(2)),
                    default=Value(3),
                    output_field=IntegerField(),
                )
            )
        )

    @admin.display(description=_("وضعیت نمایش"))
    def schedule_status(self, obj: Banner) -> str:
        labels = (
            gettext("زمان‌بندی‌شده"),
            gettext("در حال نمایش"),
            gettext("بنر دیگری جایش را گرفته"),
            gettext("تمام شده"),
        )
        return labels[cast(Any, obj).banner_status]

    @admin.display(description=_("وضعیت نمایش"))
    def state(self, obj: Banner) -> SafeString:
        tones = ("progress", "done", "attention", "closed")
        return pill(tones[cast(Any, obj).banner_status], self.schedule_status(obj))

    # Read like every other moment in the panel.
    @admin.display(description=_("شروع نمایش"), ordering="starts_at")
    def starts(self, obj: Banner) -> str:
        return self.moment(obj.starts_at)

    @admin.display(description=_("پایان نمایش"), ordering="ends_at")
    def ends(self, obj: Banner) -> str:
        return self.moment(obj.ends_at)

    @staticmethod
    def moment(at: datetime) -> str:
        return panel_moment(at)

    @admin.display(description=_("پیش‌نمایش تصاویر"))
    def art_preview(self, obj: Banner | None) -> SafeString | str:
        if not obj:
            return ""
        images = (
            (obj.phone_image, gettext("تصویر گوشی"), 100),
            (obj.desktop_image, gettext("تصویر دسکتاپ"), 50),
        )
        return format_html_join(
            "",
            '<figure class="banner-art-preview"><figcaption>{}</figcaption>'
            '<a href="{}"><img src="{}" alt="{}" width="200" height="{}"></a></figure>',
            (
                (label, file.url, file.url, label, height)
                for file, label, height in images
                if file and getattr(file, "_committed", False)
            ),
        )


@admin.register(Plan)
class PlanAdmin(
    ReadableHistoryMixin,
    PlanDeleteMixin,
    ListPageMixin,
    ReturnToAdminMixin,
    CalmFormMixin,
    PreviewAdminMixin,
):
    """Prices, stock and availability across the catalogue."""

    def get_deleted_objects(self, objs: Any, request: HttpRequest) -> Any:
        if request.method == "POST":
            # The plan before the lines of the carts it is in, as whoever shops takes them.
            plans = Plan.objects.filter(pk__in=[obj.pk for obj in objs])
            products = Product.objects.filter(pk__in=plans.values("product_id"))
            list(products.select_for_update().order_by("pk"))
            list(plans.select_for_update().order_by("pk"))
        return super().get_deleted_objects(objs, request)

    @admin.action(permissions=["delete"], description=_("Delete selected %(verbose_name_plural)s"))
    def delete_selected(self, request: HttpRequest, queryset: QuerySet[Plan]) -> Any:
        with transaction.atomic():
            return delete_selected(self, request, queryset)

    form = PlanForm
    # The list has no add button: a plan belongs to a product.
    list_before_template = "admin/list_note.html"
    list_note = _("برای افزودن پلن، صفحه‌ی محصول را باز کنید و به بخش «پلن‌ها و قیمت» بروید.")
    list_display = ["plan", "sale_state", "price", "margin", "stock", "price_checked"]
    readonly_fields = ["stock_levels"]
    stock_levels = staticmethod(stock_levels)
    fieldsets = [
        (_("پلن"), {"fields": ["product", ("title", "duration_days"), "sort_order"]}),
        (
            _("قیمت"),
            {"fields": [("cost_price", "sale_price", "min_profit", "official_price_usd")]},
        ),
        (
            _("قیمت تخفیفی"),
            {
                "fields": ["promo_price", ("promo_starts_at", "promo_ends_at")],
                "classes": ["section-promo"],
            },
        ),
        (
            _("موجودی و تعداد"),
            {
                "fields": [
                    ("stock_version", "stock_quantity", "stock_levels"),
                    ("max_quantity", "is_available"),
                ]
            },
        ),
        (
            _("اطلاعات فعال‌سازی"),
            {"fields": [("input_type", "telegram_required"), "customer_input_label"]},
        ),
        OWN_TERMS,
        (_("تأمین‌کننده"), {"fields": ["supplier_url"], "classes": ["section-supply"]}),
    ]
    list_filter = [
        SellingFilter,
        PublicStockFilter,
        "product__category",
        PromoFilter,
        StalePriceFilter,
    ]
    main_filters = (
        "product__category__id__exact",
        SellingFilter.parameter_name,
        PlanSupplierFilter.parameter_name,
    )
    empty_text = _("پلن‌ها را در صفحه‌ی هر محصول اضافه می‌کنید و بعد اینجا می‌بینید.")
    actions = ["confirm_prices", "delete_selected"]
    search_fields = ["title"]
    search_help_text = _("نام محصول یا پلن")
    list_select_related = ["product"]
    ordering = ["product__name", "sort_order"]

    def list_note_for(self, changelist: PanelChangeList) -> str:
        note = super().list_note_for(changelist)
        url = reverse("admin:catalog_product_changelist")
        link = format_html('<a href="{}">{}</a>', url, gettext("انتخاب محصول"))
        return note and format_html("{} {}", note, link)

    def get_form(self, request: Any, obj: Any = None, change: bool = False, **kwargs: Any) -> Any:
        form = super().get_form(request, obj, change=change, **kwargs)
        without_deleting(form, "product")
        return form

    def has_add_permission(self, request: HttpRequest) -> bool:
        # A plan with no product is meaningless; it is added on the product.
        return False

    def add_view(
        self,
        request: HttpRequest,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        # An old address: the refusal told the manager to ask the manager for access.
        if self.admin_site.get_model_admin(Product).has_view_or_change_permission(request):
            messages.info(request, gettext("پلن جدید را در صفحه‌ی محصول اضافه کنید."))
            return HttpResponseRedirect(reverse("admin:catalog_product_changelist"))
        return super().add_view(request, form_url, extra_context)

    def palette_search_result(
        self, request: HttpRequest, obj: Plan, kind: str
    ) -> PanelSearchResult:
        """The price tells two plans of one length apart in the panel's search."""
        return PanelSearchResult(
            title=str(obj),
            description=panel_join((kind, panel_toman(obj.sale_price))),
            link=reverse("admin:catalog_plan_change", args=[obj.pk]),
            icon="sell",
        )

    def get_fieldsets(self, request: HttpRequest, obj: Plan | None = None) -> Any:
        fieldsets = super().get_fieldsets(request, obj)
        # The add form needs the cost from whoever may only add.
        may_edit = (
            self.has_add_permission(request)
            if obj is None
            else self.has_change_permission(request, obj)
        )
        return readable_plan_fieldsets(fieldsets, request, hidden=() if may_edit else COST_FIELDS)

    def lookup_allowed(self, lookup: str, value: Any, request: HttpRequest) -> bool:
        # ?cost_price__gte= and ?supplier_url__startswith= answer with one row or none, so
        # whoever may not read a value could narrow it down in the address of the list.
        field = lookup.split("__", 1)[0]
        if field == "supplier_url" and not request.user.is_superuser:
            return False
        if field in COST_FIELDS and not self.has_change_permission(request):
            return False
        return super().lookup_allowed(lookup, value, request)

    def get_list_display(self, request: HttpRequest) -> Any:
        columns = [*super().get_list_display(request)]
        if not self.has_change_permission(request):
            # The profit is the cost said another way.
            columns.remove("margin")
        if request.user.is_superuser:
            columns.insert(-1, supply_column(plan_supply, request))
        return columns

    def get_list_filter(self, request: HttpRequest) -> Any:
        filters = [*super().get_list_filter(request)]
        return [*filters, PlanSupplierFilter] if request.user.is_superuser else filters

    def get_queryset(self, request: HttpRequest) -> QuerySet[Plan]:
        return with_supply(super().get_queryset(request), request)

    @admin.action(description=_("قیمت‌ها را امروز بررسی کردم"), permissions=["change"])
    def confirm_prices(self, request: HttpRequest, queryset: QuerySet[Plan]) -> None:
        """The prices were compared with today's supplier price and rate and still
        hold. Nothing else about the plans changes, so their history does not either."""
        count = queryset.update(price_confirmed_at=timezone.now())
        messages.success(
            request,
            gettext("بررسی قیمت %(count)s پلن ثبت شد.") % {"count": to_panel_digits(count)},
        )

    @admin.display(description=_("وضعیت فروش"), ordering="product__status")
    def sale_state(self, obj: Plan) -> SafeString:
        return pill(*sale_state(obj))

    @admin.display(description=_("موجودی"), ordering=Least("stock_quantity", "supplier_stock"))
    def stock(self, obj: Plan) -> SafeString:
        return stock_cell(obj)

    @admin.display(description=_("بررسی قیمت"), ordering="price_confirmed_at")
    def price_checked(self, obj: Plan) -> str:
        if obj.price_confirmed_at is None:
            return NOTHING
        return format_html(
            '<span class="panel-date">{}</span>', panel_jalali(obj.price_confirmed_at)
        )

    @display(description=_("پلن"), header=True, ordering="product__name")
    def plan(self, obj: Plan) -> list[Any]:
        """The product, the plan, and the address that tells two products of one name apart.
        Without room for their columns, the state and the price stand under them."""
        mark = obj.product.image.url if obj.product.image else ""
        under = format_html(
            '<span class="row-facts"><span class="row-title">{}</span><bdi>{}</bdi></span>'
            '<span class="panel-narrow">{}<span>{}</span></span>',
            obj.title,
            obj.product.slug,
            pill(*sale_state(obj)),
            self.price(obj),
        )
        name = obj.product.name
        return [format_html("<bdi>{}</bdi>", name), under, name[:1], mark]

    @admin.display(description=_("قیمت"), ordering="sale_price")
    def price(self, obj: Plan) -> str:
        effective = obj.effective_price
        if not obj.promotion_is_active:
            return amount(effective)
        # The struck original matters here: this page is where a wrong
        # promotion is spotted.
        return format_html(
            '<s class="panel-was">{}</s> {}<span class="cell-note">{}</span>',
            panel_toman(obj.sale_price, with_unit=False),
            amount(effective),
            promotion_note([obj]) or "",
        )

    @admin.display(description=_("سود"))
    def margin(self, obj: Plan) -> str:
        """What the plan actually earns at the price it is selling for today.

        Routed through `effective_price` so a running discount is counted,
        rather than a second price rule. A loss is written as one, in the
        danger colour: as a badge it looked exactly like a profit, and a
        leading minus sign is moved to the far end by the bidi algorithm.
        """
        offer, cost = offer_in_use(obj)
        if offer is not None and cost is None:
            return gettext("حساب نشده")
        price = obj.effective_price
        if price <= 0:
            if obj.cost_price <= 0:
                return NOTHING
            # No share: there is no price to take it of.
            return format_html(
                '<span class="panel-loss">{} {}</span>',
                gettext("ضرر"),
                panel_toman(obj.cost_price),
            )
        profit = price - obj.cost_price
        share = panel_percent(round(abs(profit) / price * 100))
        figure = f"{panel_toman(abs(profit), with_unit=False)} {_('تومان')}"
        if profit < 0:
            return format_html(
                '<span class="panel-loss">{} {} ({})</span>', gettext("ضرر"), figure, share
            )
        return format_html('<span class="panel-amount">{}</span> ({})', figure, share)

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[Plan], search_term: str
    ) -> tuple[QuerySet[Plan], bool]:
        term = search_term.strip()[:100]
        if not term:
            return queryset, False
        products = Product.objects.search(term).values("pk")
        return queryset.filter(Q(product__in=products) | Q(title__icontains=term)), False

    def construct_change_message(
        self, request: HttpRequest, form: Any, formsets: Any, add: bool = False
    ) -> list[dict[str, Any]]:
        message = super().construct_change_message(request, form, formsets, add)
        if not add:
            with_price_changes(message, form, inline=False)
        return message

    def save_model(self, request: HttpRequest, obj: Plan, form: Any, change: bool) -> None:
        super().save_model(request, obj, form, change)
        if change and (changes := price_changes(form)):
            # The product's history, where the plan's price is read from.
            with translation.override(None):
                entry = {"name": str(Plan._meta.verbose_name), "object": str(obj)}
            self.log_change(request, obj.product, [{"changed": {**entry, "fields": changes}}])
        settle_and_tell(request, obj.product_id, saved=[obj], edited=[form])
