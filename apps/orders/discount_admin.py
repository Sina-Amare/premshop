"""Discount codes in the panel: the form in the order one thinks, and what it does in words."""

from __future__ import annotations

import re
from typing import Any, ClassVar, cast

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import models
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from unfold.admin import TabularInline

from apps.catalog.admin_form import CalmFormMixin
from apps.catalog.delete_page import DeletePageMixin, Instead
from apps.catalog.models import Product
from apps.core.admin_lists import ListPageMixin, yes_no_filter
from apps.core.admin_return import MissingRecordMixin
from apps.core.form_snapshot import KeepsNewerValues
from apps.core.formatting import panel_jalali, panel_toman, to_panel_digits
from apps.core.panel_dates import ends_the_day
from apps.orders import discount_words
from apps.orders.models import DiscountCode, DiscountRedemption, Order

WRONG_CODE = _("کد باید ۴ تا ۸ حرف انگلیسی یا عدد باشد.")


def reduction(code: DiscountCode) -> str:
    if code.kind == DiscountCode.Kind.PERCENT:
        return f"{to_panel_digits(code.value)} {gettext('درصد')}"
    return panel_toman(code.value)


class DiscountForm(KeepsNewerValues):
    read_with: ClassVar[dict[str, str]] = {"value": "kind"}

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
            "code": _("۴ تا ۸ حرف انگلیسی یا عدد."),
            "value": _("برای «درصدی» عدد درصد را بنویسید و برای «مبلغ ثابت» مبلغ را به تومان."),
            "max_uses": _(
                "هر سفارش یک بار حساب می‌شود. اگر محصولات تخفیف‌دارش پیش از تحویل "
                "لغو شود، دیگر حساب نمی‌شود. اگر محدودیت ندارد، خالی بگذارید."
            ),
            "per_user_limit": _("اگر محدودیت ندارد، خالی بگذارید."),
            "min_order_amount": _(
                "جمع همه‌ی محصولات سفارش پیش از تخفیف، حتی آن‌هایی که کد رویشان کار "
                "نمی‌کند. اگر حداقل ندارد، خالی بگذارید."
            ),
            "valid_from": _("اگر باید از همین حالا شروع شود، خالی بگذارید."),
            "valid_until": _("اگر پایان ندارد، خالی بگذارید."),
            "is_active": _(
                "کدی که در سفارشی استفاده شده حذف نمی‌شود. اگر نمی‌خواهید دیگر کار "
                "کند، «فعال» را خاموش کنید."
            ),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if "code" in self.fields:
            code = self.fields["code"]
            code.widget.attrs.update(
                {"dir": "ltr", "autocapitalize": "characters", "data-format": "code"}
            )
            # A box that stops taking letters at the eighth saved «NOWRUZ1405» as «NOWRUZ14»
            # without a word. All of it is taken, and refused with the reason.
            code.widget.attrs.pop("maxlength", None)
            code.error_messages["max_length"] = WRONG_CODE
        ends_the_day(self, "valid_until")

    def clean_code(self) -> str:
        code = str(self.cleaned_data["code"]).strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{4,8}", code):
            raise forms.ValidationError(WRONG_CODE)
        return code

    def locked_row(self) -> models.Model:
        """Checkout locks the products before the code, so this does too."""
        chosen = [product.pk for product in self.cleaned_data.get("products") or ()]
        list(Product.objects.select_for_update().filter(pk__in=chosen).order_by("pk"))
        return super().locked_row()

    def shown_value(self, row: models.Model, name: str) -> str:
        # «۲۰ تومان» would be wrong of a code that takes twenty percent off.
        return (
            reduction(cast(DiscountCode, row))
            if name == "value"
            else super().shown_value(row, name)
        )

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        for name in ("value", "max_uses", "per_user_limit"):
            if cleaned.get(name) is not None and cleaned[name] <= 0:
                self.add_error(
                    name,
                    forms.ValidationError(_("عددی بزرگ‌تر از صفر وارد کنید."), "not_positive"),
                )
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
                        "با این درصد، مبلغ سفارش صفر می‌شود و سفارش صفر تومانی را "
                        "نمی‌شود ثبت کرد. درصد را کمتر کنید یا فقط بعضی محصولات را "
                        "انتخاب کنید."
                    ),
                )
        minimum = cleaned.get("min_order_amount")
        if minimum is not None and minimum < 0:
            self.add_error(
                "min_order_amount",
                forms.ValidationError(_("صفر یا عددی بزرگ‌تر وارد کنید."), "not_positive"),
            )
        start, end = cleaned.get("valid_from"), cleaned.get("valid_until")
        if start and end and start >= end:
            self.add_error("valid_until", _("پایان اعتبار باید بعد از شروع باشد."))
        elif end and end <= timezone.now() and "valid_until" in self.changed_data:
            # Only a date typed now. A code that ended last month stays open to every other edit.
            self.add_error("valid_until", forms.ValidationError(_("این تاریخ گذشته است."), "past"))
        if cleaned.get("scope") == DiscountCode.Scope.SELECTED and not cleaned.get("products"):
            # A product marked in the first list is not in the code yet; the button puts it there.
            self.add_error(
                "products",
                _(
                    "محصول را در فهرست «محصولات قابل انتخاب» انتخاب کنید و «افزودن محصولات"
                    " انتخاب‌شده» را بزنید."
                ),
            )
        return cleaned


class RedemptionInline(TabularInline):
    model = DiscountRedemption
    template = "admin/orders/discountcode/_uses.html"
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


class DiscountAdmin(DeletePageMixin, MissingRecordMixin, ListPageMixin, CalmFormMixin):
    form = DiscountForm
    delete_confirmation_template = "admin/catalog/delete_confirmation.html"
    change_form_template = "admin/orders/discountcode/change_form.html"
    change_form_after_template = "admin/orders/discountcode/_effect.html"
    list_display = ("code", "discount_value", "state", "uses", "period")
    search_fields = ("code",)
    search_help_text = _("کد")
    list_filter = (
        ("is_active", yes_no_filter(_("وضعیت کد"), _("فعال"), _("غیرفعال"))),
        "kind",
        "scope",
    )
    filter_horizontal = ("products",)
    readonly_fields = ("active_uses", "created")
    inlines = (RedemptionInline,)
    empty_text = _("یک کد بسازید تا مشتری هنگام پرداخت آن را وارد کند و تخفیف بگیرد.")
    ordering = ("-created_at", "-pk")
    # In the order one thinks: what the customer types, what it takes off, how often, how long.
    fieldsets = (
        (
            _("کد و مقدار تخفیف"),
            {"classes": ("section-code",), "fields": ("code", ("kind", "value"))},
        ),
        (
            _("محصولات این کد"),
            {"classes": ("section-products",), "fields": ("scope", "products")},
        ),
        (
            _("محدودیت استفاده"),
            {
                "classes": ("section-limits",),
                "fields": (("max_uses", "per_user_limit"), "min_order_amount"),
            },
        ),
        (
            _("زمان اعتبار"),
            {"classes": ("section-dates",), "fields": (("valid_from", "valid_until"),)},
        ),
        (_("وضعیت"), {"classes": ("section-state",), "fields": ("is_active",)}),
    )

    def get_fieldsets(self, request: HttpRequest, obj: Any = None) -> Any:
        fieldsets = list(super().get_fieldsets(request, obj))
        if obj:
            name, options = fieldsets[-1]
            fields = (*options["fields"], ("active_uses", "created"))
            fieldsets[-1] = (name, {**options, "fields": fields})
        return fieldsets

    def get_form(
        self, request: HttpRequest, obj: Any = None, change: bool = False, **kwargs: Any
    ) -> Any:
        form = super().get_form(request, obj, change, **kwargs)
        # A code picks from the products the shop has. The unnamed button beside the picker
        # opened a new product in a small window, in the middle of writing a code.
        if "products" in form.base_fields:
            form.base_fields["products"].widget.can_add_related = False
        return form

    def get_urls(self) -> Any:
        return [
            path(
                "summary/",
                self.admin_site.admin_view(self.summary_view),
                name="orders_discountcode_summary",
            ),
            *super().get_urls(),
        ]

    def summary_view(self, request: HttpRequest) -> HttpResponse:
        """What the form on the screen would do, in words, before it is saved. Nothing is
        written, and a field that is still wrong is left out of the sentences."""
        if not (self.has_add_permission(request) or self.has_change_permission(request)):
            raise PermissionDenied
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        form = self.get_form(request)(request.POST)
        form.is_valid()
        return render(
            request,
            "admin/orders/discountcode/_summary.html",
            {"sentences": discount_words.of_form(form.cleaned_data, form.errors)},
        )

    def render_change_form(
        self, request: HttpRequest, context: dict[str, Any], *args: Any, **kwargs: Any
    ) -> HttpResponse:
        code = context.get("original")
        if code is not None:
            context["sentences"] = discount_words.of_code(code)
            context["code_state"] = discount_words.state(code, timezone.now())
        form = context["adminform"].form
        if form.is_bound:
            # A refused save shows what was typed, and the sentences are about that too.
            typed = {**form.cleaned_data, **form.typed_over}
            wrong = form.errors.keys() - form.typed_over.keys()
            context["sentences"] = discount_words.of_form(typed, wrong)
        return super().render_change_form(request, context, *args, **kwargs)

    # A code not yet saved has no uses, creation time or redemptions to show.
    def get_readonly_fields(self, request: HttpRequest, obj: Any = None) -> Any:
        return super().get_readonly_fields(request, obj) if obj else ()

    def get_inlines(self, request: HttpRequest, obj: Any) -> Any:
        return super().get_inlines(request, obj) if obj else ()

    @admin.display(description=_("تخفیف"))
    def discount_value(self, obj: DiscountCode) -> str:
        scope = obj.get_scope_display()
        return gettext("%(amount)s، %(scope)s") % {"amount": reduction(obj), "scope": scope}

    @admin.display(description=_("وضعیت"), ordering="is_active")
    def state(self, obj: DiscountCode) -> str:
        label, tone = discount_words.state(obj, timezone.now())
        return format_html('<span class="panel-pill" data-tone="{}">{}</span>', tone, label)

    @admin.display(description=_("استفاده"), ordering="used_count")
    def uses(self, obj: DiscountCode) -> str:
        if not obj.used_count and obj.max_uses is None:
            return gettext("استفاده نشده")
        used = to_panel_digits(obj.used_count)
        if obj.max_uses is None:
            return gettext("%(used)s بار") % {"used": used}
        return gettext("%(used)s از %(limit)s بار") % {
            "used": used,
            "limit": to_panel_digits(obj.max_uses),
        }

    @admin.display(description=_("اعتبار"), ordering="valid_until")
    def period(self, obj: DiscountCode) -> str:
        return discount_words.period(obj.valid_from, obj.valid_until) or gettext("بدون پایان")

    @admin.display(description=_("تعداد استفاده، بدون سفارش‌های لغوشده"))
    def active_uses(self, obj: DiscountCode) -> str:
        return to_panel_digits(obj.used_count)

    @admin.display(description=_("زمان ایجاد"))
    def created(self, obj: DiscountCode) -> str:
        return panel_jalali(obj.created_at)

    def save_model(self, request: HttpRequest, obj: DiscountCode, form: Any, change: bool) -> None:
        if change:
            # No product is locked here: checkout locks them before the code, and this save already
            # has the code. A product it adds was sent with the form, which locked it (locked_row).
            obj.used_count = DiscountCode.objects.select_for_update().get(pk=obj.pk).used_count
        else:
            # M2M inserts check product foreign keys after saving the code.
            list(
                Product.objects.select_for_update()
                .filter(pk__in=form.cleaned_data["products"])
                .order_by("pk")
            )
        super().save_model(request, obj, form, change)

    def delete_losses(self, request: HttpRequest, obj: DiscountCode) -> list[str]:
        return [gettext("مشتری دیگر نمی‌تواند این کد را وارد کند.")]

    def delete_instead(self, request: HttpRequest, obj: DiscountCode) -> Instead | None:
        if not obj.is_active:
            return None
        return Instead(
            gettext("اگر فقط می‌خواهید فعلاً کار نکند، «فعال» را در صفحه‌ی کد خاموش کنید."),
            reverse("admin:orders_discountcode_change", args=[obj.pk]) + "#id_is_active",
            gettext("مشاهده‌ی صفحه‌ی کد"),
        )

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        # A code an order used stays with that order's record; one never used can go.
        return (
            obj is not None
            and super().has_delete_permission(request, obj)
            and not Order.objects.filter(discount_code=obj).exists()
            and not DiscountRedemption.objects.filter(discount_code=obj).exists()
        )
