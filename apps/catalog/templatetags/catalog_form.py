"""What the catalogue's form templates ask of a section, a row or a plan."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from django import template
from django.http import HttpRequest

from apps.catalog import form_layout
from apps.catalog.models import Plan, ProductQuestion, ProductSection
from apps.core.formatting import panel_jalali, panel_moment, panel_toman, to_panel_digits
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
    value = getattr(field.form.instance, str(field.field["name"]), None)
    if isinstance(value, Decimal):
        return panel_toman(value, with_unit=False)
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
def plan_supply(context: Any, plan: Plan | None, anchor: str = "") -> str:
    """The plan's suppliers, each link leading back to this form. The owner alone sees it."""
    request = context.get("request")
    if not isinstance(request, HttpRequest) or not request.user.is_superuser:
        return ""
    from apps.catalog import supplier_watch_admin

    return supplier_watch_admin.render_plan_supply_inline_html(
        plan, back=page_address(request, anchor=anchor)
    )
