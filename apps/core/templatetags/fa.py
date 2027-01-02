"""Template filters for Persian display. Presentation only — no logic here."""

from __future__ import annotations

import re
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


@register.filter(name="panel_digits")
def panel_digits(value: object) -> str:
    return formatting.to_panel_digits(value)


@register.filter(name="panel_count")
def panel_count(value: int) -> str:
    """A count in the panel's digits, its thousands apart: «۴,۰۴۲»."""
    return formatting.panel_toman(int(value), with_unit=False)


@register.filter(name="panel_decimal")
def panel_decimal(value: Decimal | int | float | None) -> str:
    return formatting.panel_decimal(value)


@register.filter(name="panel_flash")
def panel_flash(value: object) -> object:
    """A panel message written all in Persian, such as Django's count of a bulk delete,
    in the panel's digits; one with any Latin in it (an address, a code, a link) is left
    as written, since its digits belong to that text."""
    if re.search(r"[A-Za-z]", str(value)):
        return value
    return formatting.to_panel_digits(value)


@register.filter(name="panel_name")
def panel_name(value: object) -> str:
    """An account's name, which is its mobile number or its email: the number in the panel's
    digits, whole only for whoever may know it, and an address untouched, since the digits of
    an address are part of it."""
    text = str(value)
    if not re.fullmatch(r"09[0-9]{9}", text):
        return text
    return formatting.to_panel_digits(formatting.shown_phone(text))


@register.filter(name="name_direction")
def name_direction(value: object) -> str:
    """The `dir` of a record's name. A name of several parts reads the way the page does, and so
    does one with Persian in it on a Persian page: `auto` would read it from its first letter,
    which a Latin name or code turns around."""
    text = str(value)
    several = text.startswith("\u2068") and text.index("\u2069") < len(text) - 1
    if formatting.panel_is_english():
        return "ltr" if several else "auto"
    return "rtl" if several or re.search("[\u0600-\u06ff]", text) else "auto"


@register.filter(name="is_name")
def is_name(title: object) -> bool:
    """Whether a page's title is a name somebody gave, isolated as one, and not a sentence."""
    return str(title).startswith("\u2068")


@register.filter
def text_direction(text: str) -> str:
    """The `dir` of a text in the other language than the page, where its full stop would jump to
    the front. `auto` would turn round a Persian text that opens with a Latin name."""
    if re.search("[\u0600-\u06ff]", text):
        return mark_safe(' dir="rtl"') if formatting.panel_is_english() else ""  # nosec B308, B703
    if re.search("[A-Za-z]", text) and not formatting.panel_is_english():
        return mark_safe(' dir="ltr"')  # nosec B308, B703
    return ""


def _isolated(text: str) -> str:
    """The text as one run: right to left beside Persian words, plain beside English ones."""
    if formatting.panel_is_english():
        return format_html("<bdi>{}</bdi>", text)
    return format_html('<bdi dir="rtl">{}</bdi>', text)


@register.filter
def panel_noun(name: object) -> str:
    """A model's name inside a sentence, without the capital its English label has."""
    return formatting.panel_noun(name)


@register.filter(name="panel_date")
def panel_date(value: datetime | date | None) -> str:
    """A Jalali date as one right-to-left run: beside English words it is reordered
    into «۱۲ ۱۴۰۵ آذر» unless isolated. The English panel writes it left to right."""
    if value is None:
        return ""
    return _isolated(formatting.panel_jalali(value))


@register.filter(name="panel_when")
def panel_when(value: datetime | None) -> str:
    """The date and the Tehran time of a moment, isolated the same way."""
    if value is None:
        return ""
    return _isolated(formatting.panel_moment(value))


@register.filter(name="panel_jalali")
def panel_jalali(value: datetime | date | None) -> str:
    return formatting.panel_jalali(value)


@register.filter(name="panel_moment")
def panel_moment(value: datetime | None, unit: str = "") -> str:
    """A moment's date and time as plain text, with the seconds when asked: `|panel_moment:"s"`."""
    return "" if value is None else formatting.panel_moment(value, seconds=unit == "s")


@register.filter(name="panel_toman")
def panel_toman(value: Decimal | int | None) -> str:
    return "" if value is None else formatting.panel_toman(value)


@register.filter(name="panel_toman_plain")
def panel_toman_plain(value: Decimal | int | None) -> str:
    return "" if value is None else formatting.panel_toman(value, with_unit=False)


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


@register.filter(name="tg_isolate")
def tg_isolate(value: object) -> str:
    """Unicode bidi isolation for Telegram Rich HTML, which does not allow `<bdi>`.

    Handles opening with `@` take an explicit LTR isolate so `@` stays on the left;
    other Latin product or plan names take FSI/PDI so adjacent Persian digits stay in order.
    """
    text = "" if value is None else str(value)
    if text.startswith("@") and re.search(r"[A-Za-z]", text):
        return f"\u2066{text}\u2069"
    if re.search(r"[A-Za-z]", text):
        return f"\u2068{text}\u2069"
    return text


@register.filter(name="jalali")
def jalali(value: datetime | date | None) -> str:
    return formatting.format_jalali(value)


@register.filter(name="moment")
def moment(value: datetime | None) -> str:
    """A date with its Tehran time: «۱۲ دی ۱۴۰۵، ساعت ۱۸:۰۵»."""
    return formatting.format_moment(value) if value else ""


@register.filter(name="jalali_numeric")
def jalali_numeric(value: datetime | date | None) -> str:
    return formatting.format_jalali(value, with_month_name=False)


@register.filter(name="clock")
def clock(seconds: int | None) -> str:
    return "" if seconds is None else formatting.format_clock(seconds)


@register.filter(name="offer_clock")
def offer_clock(seconds: int | None) -> str:
    return "" if seconds is None else formatting.format_offer_clock(seconds)
