"""Template filters for Persian display. Presentation only — no logic here."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from django import template
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from apps.core import formatting
from apps.core.richtext import isolate_latin

register = template.Library()


@register.filter(name="toman")
def toman(value: Decimal | int | None) -> str:
    return "" if value is None else formatting.format_toman(value)


@register.filter(name="toman_plain")
def toman_plain(value: Decimal | int | None) -> str:
    return "" if value is None else formatting.format_toman(value, with_unit=False)


@register.filter(name="fa_digits")
def fa_digits(value: object) -> str:
    return formatting.to_persian_digits(value)


@register.filter(name="price_html")
def price_html(value: Decimal | int | None) -> str:
    """Render the price component: numeral and currency word set separately.

    They differ in family, size and weight by design, so they cannot be one
    string. Zero renders «رایگان» with no currency word.
    """
    if value is None:
        return ""
    if int(value) == 0:
        # Constant markup, no interpolation — nothing to escape.
        return mark_safe(
            '<span class="price"><span class="price__num">رایگان</span></span>'
        )  # noqa: S308  # nosec B308
    return format_html(
        '<span class="price"><span class="price__num">{}</span>'
        '<span class="price__cur">تومان</span></span>',
        formatting.format_toman(value, with_unit=False),
    )


@register.filter(name="bdi")
def bdi(value: str | None) -> str:
    """Operator-written plain text with each Latin run isolated (`isolate_latin`)."""
    return isolate_latin(value or "")


@register.filter(name="jalali")
def jalali(value: datetime | date | None) -> str:
    return formatting.format_jalali(value)


@register.filter(name="jalali_numeric")
def jalali_numeric(value: datetime | date | None) -> str:
    return formatting.format_jalali(value, with_month_name=False)


@register.filter(name="clock")
def clock(seconds: int | None) -> str:
    return "" if seconds is None else formatting.format_clock(seconds)


@register.filter(name="offer_clock")
def offer_clock(seconds: int | None) -> str:
    return "" if seconds is None else formatting.format_offer_clock(seconds)
