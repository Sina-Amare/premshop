"""What the catalogue's form templates ask of a section, a row or a plan."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from django import template
from django.http import HttpRequest
from django.utils.html import format_html
from django.utils.translation import gettext

from apps.catalog import form_layout
from apps.catalog.admin_guide import manage_supply_url
from apps.catalog.admin_lists import unsupplied
from apps.catalog.models import Plan, Product, ProductQuestion, ProductSection
from apps.core.formatting import panel_decimal, panel_jalali, panel_moment, to_panel_digits
from apps.core.panel_links import page_address

register = template.Library()


@register.simple_tag
def fold(fieldset: Any) -> form_layout.Fold:
    return form_layout.fold(fieldset)


@register.filter
def readonly_value(field: Any) -> str:
    """A price, a count or a date in a field that can only be read, as the panel writes them.

    Django prints «1450000» there, seven digits with nothing between them, and a Gregorian
    date. Empty for every other value, which the template then shows as it is.
    """
    row, name = field.form.instance, str(field.field["name"])
    if isinstance(row, Plan) and name in Plan.TERMS and name not in row.own_terms:
        return gettext("مثل محصول")
    if isinstance(row, Plan | Product) and name == "warranty":
        return str(row.get_warranty_display())
    return _written(getattr(row, name, None))


@register.filter
def kept_value(field: Any) -> str:
    """The same for a box of a form that is disabled for this row (_field.html)."""
    return _written(getattr(field.field.form.instance, field.field.name, None))


def _written(value: Any) -> str:
    if isinstance(value, Decimal):
        return panel_decimal(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return to_panel_digits(value)
    if isinstance(value, datetime):
        return panel_moment(value)
    if isinstance(value, date):
        return panel_jalali(value)
    return ""


@register.simple_tag
def plan_facts(plan: Plan) -> list[str]:
    return form_layout.plan_facts(plan)


def _supplier_term_note(context: Any, plan: Plan, name: str) -> str:
    said = (
        gettext("تا وقتی از تأمین‌کننده‌ی فعلی می‌خرید، یادداشت او را به‌جای این می‌بینید.")
        if name == "delivery_template"
        else gettext("تا وقتی از تأمین‌کننده‌ی فعلی می‌خرید، مشتری شرایط او را به‌جای این می‌بیند.")
    )
    request = context.get("request")
    if not isinstance(request, HttpRequest) or not request.user.is_superuser:
        return said
    anchor = "" if context.get("original") == plan else "plans-group"
    return format_html(
        '{} <a href="{}">{}</a>',
        said,
        manage_supply_url(plan, page_address(request, anchor=anchor)),
        gettext("شرایط تأمین‌کننده"),
    )


@register.simple_tag(takes_context=True)
def supply_note(context: Any, field: Any) -> str:
    """What a plan's supplier says of a box on its form: whose price the cost is, and how many the
    supplier has beside the operator's own count. Its name is the owner's alone (ADR-0014)."""
    box = field.field
    plan = box.form.instance
    if not isinstance(plan, Plan):
        return ""
    # A supplier's own hours put the plan's sentence about time aside too (`Plan.terms_from`).
    asked = {box.name, "delivery_hours"} if box.name == "delivery_note" else {box.name}
    if asked & plan.supplier_terms.keys():
        return _supplier_term_note(context, plan, box.name)
    if box.name == "stock_quantity" and plan.supplier_stock is not None:
        if stopped := unsupplied(plan):
            return stopped[1]
        return gettext("موجودی تأمین‌کننده: %(count)s عدد") % {
            "count": to_panel_digits(plan.supplier_stock)
        }
    if box.name != "cost_price" or not box.field.disabled:
        return ""
    source = form_layout.cost_source(plan)
    request = context.get("request")
    if source is None or not isinstance(request, HttpRequest) or not request.user.is_superuser:
        return gettext("وقتی قیمت تأمین‌کننده عوض شود، این عدد هم خودکار به‌روز می‌شود.")
    anchor = "" if context.get("original") == plan else "plans-group"
    return format_html(
        gettext("وقتی قیمت {supplier} عوض شود، این عدد هم خودکار به‌روز می‌شود."),
        supplier=format_html(
            '<a href="{}"><bdi>{}</bdi></a>',
            manage_supply_url(plan, page_address(request, anchor=anchor)),
            source.label,
        ),
    )


@register.filter
def row_name(row: ProductSection | ProductQuestion) -> str:
    """A closed row's name: a section's heading, or its kind when it has none."""
    if isinstance(row, ProductSection):
        return row.title or row.get_kind_display()
    return row.question


@register.filter
def row_note(row: ProductSection | ProductQuestion) -> str:
    """The words after the name: a section's kind, where its heading does not say it."""
    if isinstance(row, ProductSection) and row.title and row.title != row.get_kind_display():
        return row.get_kind_display()
    return ""


@register.simple_tag(takes_context=True)
def supply_return(context: Any, model_name: str) -> str:
    """Where the supplier buttons of this form lead back to: the part of it they stand in."""
    anchor = "plans-group" if model_name == "product" else "section-supply"
    return page_address(context["request"], anchor=anchor)


@register.simple_tag(takes_context=True)
def plan_supply(context: Any, plan: Plan | None, anchor: str = "") -> str:
    """The plan's suppliers, each link leading back to this form. The owner alone sees it."""
    request = context.get("request")
    if not isinstance(request, HttpRequest) or not request.user.is_superuser:
        return ""
    from apps.catalog import supplier_watch_admin

    return supplier_watch_admin.render_plan_supply_inline_html(
        plan, back=page_address(request, anchor=anchor)
    )
