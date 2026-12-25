"""The panel's page of who opened customers' confidential details, across every order."""

from __future__ import annotations

from typing import Any

from django.contrib import admin
from django.db.models import F, QuerySet
from django.db.models.fields.json import KeyTextTransform
from django.http import HttpRequest
from django.utils.html import format_html
from django.utils.translation import gettext, pgettext_lazy
from django.utils.translation import gettext_lazy as _

from apps.accounts.models import User
from apps.core.admin import NOTHING, RecordPageMixin
from apps.core.admin_lists import ListPageMixin
from apps.core.formatting import (
    panel_jalali,
    panel_join,
    panel_moment,
    panel_weekday,
    to_panel_digits,
)
from apps.core.panel_links import page_address
from apps.core.templatetags.fa import panel_name
from apps.orders import panel_steps
from apps.orders.models import CredentialAccessLog


def _by_colleagues() -> QuerySet[CredentialAccessLog]:
    # Customers open their own deliveries far more often; those rows are on the order's page.
    return CredentialAccessLog.objects.filter(source=CredentialAccessLog.Source.PANEL)


def _narrowed(
    chosen: admin.SimpleListFilter, queryset: QuerySet[CredentialAccessLog], lookup: str
) -> QuerySet[CredentialAccessLog]:
    if (value := chosen.value()) is None:
        return queryset
    # A day or a colleague the list does not offer has no rows, and may be no day at all.
    offered = value in dict(chosen.lookup_choices)
    return queryset.filter(**{lookup: value}) if offered else queryset.none()


class ColleagueFilter(admin.SimpleListFilter):
    title = _("همکار")
    parameter_name = "who"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, str]]:
        named = User.objects.filter(pk__in=_by_colleagues().values("user")).order_by("pk")
        return [(str(user.pk), panel_name(user)) for user in named]

    def queryset(
        self, request: HttpRequest, queryset: QuerySet[CredentialAccessLog]
    ) -> QuerySet[CredentialAccessLog]:
        return _narrowed(self, queryset, "user")


class DayFilter(admin.SimpleListFilter):
    """The days on which something was opened, as Tehran counts them."""

    title = pgettext_lazy("a date", "روز")
    parameter_name = "day"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, str]]:
        return [
            (f"{day:%Y-%m-%d}", f"{panel_weekday(day)} {panel_jalali(day)}")
            for day in _by_colleagues().datetimes("created_at", "day", order="DESC")
        ]

    def queryset(
        self, request: HttpRequest, queryset: QuerySet[CredentialAccessLog]
    ) -> QuerySet[CredentialAccessLog]:
        return _narrowed(self, queryset, "created_at__date")


class AccessLogAdmin(RecordPageMixin, ListPageMixin):
    """Read-only; the owner's, and whoever is given its view permission. The rows say what kind
    of detail was opened, never what it was: no encrypted column is read here."""

    list_filter = (ColleagueFilter, DayFilter)
    main_filters = ("who", "day")
    ordering = ("-created_at", "-pk")
    actions = None
    palette_private = True
    counted_noun = _("بار")
    list_note = _(
        "اگر خود مشتری اطلاعاتش را باز کرده باشد، در صفحه‌ی همان سفارش نوشته شده است. هر ردیف "
        "یک سال می‌ماند."
    )
    list_note_is_fact = True
    list_before_template = "admin/list_note.html"
    empty_title = _("هنوز همکاری این اطلاعات را باز نکرده است")
    empty_text = _(
        "هر بار که همکاری اطلاعات فعال‌سازی یا تحویل یک مشتری را باز کند، اینجا ثبت می‌شود."
    )
    record_fields = (
        "opened_at",
        "account_shown",
        "order_shown",
        "product_shown",
        "target_shown",
        "ip_shown",
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[CredentialAccessLog]:
        return (
            super()
            .get_queryset(request)
            .filter(source=CredentialAccessLog.Source.PANEL)
            .select_related("user")
            .annotate(
                order_id=F("order_item__order_id"),
                order_number=F("order_item__order__order_number"),
                item_name=KeyTextTransform("name", "order_item__product_snapshot"),
                item_plan=KeyTextTransform("plan_title", "order_item__product_snapshot"),
            )
        )

    def get_list_display(self, request: HttpRequest) -> tuple[Any, ...]:
        if not (
            request.user.has_perm("orders.view_order")
            or request.user.has_perm("orders.change_order")
        ):
            return self.record_fields
        # An order opened from here leads back to this filter and page.
        back = page_address(request)

        @admin.display(description=_("سفارش"), ordering="order_number")
        def order_linked(obj: Any) -> str:
            return format_html(
                '<a class="order-number" href="{}">{}</a>',
                panel_steps.order_url(obj.order_id, back),
                to_panel_digits(obj.order_number),
            )

        return tuple(order_linked if name == "order_shown" else name for name in self.record_fields)

    @admin.display(description=_("زمان باز کردن"), ordering="created_at")
    def opened_at(self, obj: CredentialAccessLog) -> str:
        return panel_moment(obj.created_at, seconds=True)

    @admin.display(description=_("همکار"), ordering="user")
    def account_shown(self, obj: CredentialAccessLog) -> str:
        return format_html(
            '<bdi class="order-customer{}" dir="ltr">{}</bdi>',
            " order-customer--number" if obj.user.phone else "",
            panel_name(obj.user),
        )

    @admin.display(description=_("سفارش"), ordering="order_number")
    def order_shown(self, obj: Any) -> str:
        return to_panel_digits(obj.order_number)

    @admin.display(description=_("محصول"))
    def product_shown(self, obj: Any) -> str:
        # Isolated, or a Latin name pulls the comma and the plan's number to its own side.
        return panel_join(f"\u2068{part}\u2069" for part in (obj.item_name, obj.item_plan) if part)

    @admin.display(description=_("چه چیزی"), ordering="target")
    def target_shown(self, obj: CredentialAccessLog) -> str:
        return obj.get_target_display()

    @admin.display(description=_("نشانی شبکه"), ordering="ip")
    def ip_shown(self, obj: CredentialAccessLog) -> str:
        return format_html('<bdi dir="ltr">{}</bdi>', obj.ip) if obj.ip else NOTHING

    def render_change_form(
        self, request: HttpRequest, context: dict[str, Any], *args: Any, **kwargs: Any
    ) -> Any:
        name = gettext("دیدن اطلاعات سفارش %(number)s") % {
            "number": to_panel_digits(context["original"].order_number)
        }
        request.panel_page_name = name  # type: ignore[attr-defined]
        context.update(title=name, subtitle=None)
        return super().render_change_form(request, context, *args, **kwargs)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: CredentialAccessLog | None = None
    ) -> bool:
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: CredentialAccessLog | None = None
    ) -> bool:
        return False
