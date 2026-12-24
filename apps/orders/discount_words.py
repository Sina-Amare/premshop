"""A discount code in plain sentences: what it takes off, for whom, how often and until when.

The panel shows them beside the form, from a saved code and from what is typed but not saved,
so both read the same facts. The rules themselves are in services.discount_for.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.utils.translation import gettext, ngettext

from apps.core.formatting import panel_join, panel_moment, panel_toman, to_panel_digits
from apps.orders.models import DiscountCode

_NAMED = 3


def state(code: DiscountCode, at: datetime) -> tuple[str, str]:
    """Whether a customer can use the code now, and the colour of that answer."""
    if not code.is_active:
        return gettext("غیرفعال"), "closed"
    if code.valid_until and at >= code.valid_until:
        return gettext("تمام شده"), "closed"
    if code.max_uses is not None and code.used_count >= code.max_uses:
        return gettext("ظرفیت تمام شده"), "attention"
    if code.valid_from and at < code.valid_from:
        return gettext("هنوز شروع نشده"), "progress"
    return gettext("فعال"), "done"


def period(start: datetime | None, end: datetime | None) -> str:
    if start and end:
        return gettext("از %(start)s تا %(end)s") % {
            "start": panel_moment(start),
            "end": panel_moment(end),
        }
    if start:
        return gettext("از %(start)s، بدون پایان") % {"start": panel_moment(start)}
    if end:
        return gettext("تا %(end)s") % {"end": panel_moment(end)}
    return ""


def of_code(code: DiscountCode) -> list[str]:
    names = (
        list(code.products.order_by("name").values_list("name", flat=True))
        if code.scope == DiscountCode.Scope.SELECTED
        else []
    )
    facts = {
        name: getattr(code, name)
        for name in (
            "kind",
            "value",
            "scope",
            "max_uses",
            "per_user_limit",
            "min_order_amount",
            "valid_from",
            "valid_until",
            "is_active",
        )
    }
    return _sentences(facts, names)


def of_form(cleaned: dict[str, Any], wrong: Collection[str] = ()) -> list[str]:
    """What the typed form would do. A field in `wrong` has no value yet, which is not the same
    as an empty one: nothing is said about it, where empty would read as «no limit»."""
    products = cleaned.get("products")
    return _sentences(cleaned, [product.name for product in products or ()], wrong)


def _products(names: Collection[str]) -> str:
    shown = panel_join(f"\u2068{name}\u2069" for name in list(names)[:_NAMED])
    if len(names) <= _NAMED:
        return shown
    return gettext("%(names)s و %(rest)s محصول دیگر") % {
        "names": shown,
        "rest": to_panel_digits(len(names) - _NAMED),
    }


def _amount(facts: dict[str, Any], names: Collection[str]) -> str:
    value: Decimal | None = facts.get("value")
    if value is None or value <= 0 or not facts.get("kind"):
        return ""
    selected = facts.get("scope") == DiscountCode.Scope.SELECTED
    if selected and not names:
        return gettext("هنوز محصولی برای این کد انتخاب نشده است.")
    if facts["kind"] == DiscountCode.Kind.PERCENT:
        words = {"amount": to_panel_digits(int(value))}
        if selected:
            return gettext("%(amount)s درصد از قیمت این محصولات کم می‌کند: %(products)s.") % {
                **words,
                "products": _products(names),
            }
        return gettext("%(amount)s درصد از قیمت همه‌ی محصولات کم می‌کند.") % words
    words = {"amount": panel_toman(value)}
    if selected:
        # Once per order, off their sum (services._discount). «off the price of these products»
        # read as that much off each.
        return gettext(
            "در هر سفارش، یک بار %(amount)s از جمع این محصولات کم می‌کند: %(products)s."
        ) % {**words, "products": _products(names)}
    return gettext("%(amount)s از جمع سفارش کم می‌کند.") % words


def _limits(facts: dict[str, Any], wrong: Collection[str]) -> str:
    if "max_uses" in wrong or "per_user_limit" in wrong:
        return ""
    total, each = facts.get("max_uses"), facts.get("per_user_limit")
    if total and each:
        return gettext(
            "در کل %(total)s بار کار می‌کند و هر مشتری حداکثر %(each)s بار می‌تواند از "
            "آن استفاده کند."
        ) % {
            "total": to_panel_digits(total),
            "each": to_panel_digits(each),
        }
    if total:
        return ngettext(
            "در کل %(total)s بار کار می‌کند.", "در کل %(total)s بار کار می‌کند.", total
        ) % {"total": to_panel_digits(total)}
    if each:
        return ngettext(
            "هر مشتری حداکثر %(each)s بار می‌تواند از آن استفاده کند.",
            "هر مشتری حداکثر %(each)s بار می‌تواند از آن استفاده کند.",
            each,
        ) % {"each": to_panel_digits(each)}
    return gettext("تعداد استفاده محدود نیست.")


def _valid(facts: dict[str, Any], wrong: Collection[str]) -> str:
    if "valid_from" in wrong or "valid_until" in wrong:
        return ""
    when = period(facts.get("valid_from"), facts.get("valid_until"))
    if when:
        return gettext("%(period)s اعتبار دارد.") % {"period": when}
    return gettext("از همین حالا کار می‌کند و تاریخ پایان ندارد.")


def _sentences(
    facts: dict[str, Any], names: Collection[str], wrong: Collection[str] = ()
) -> list[str]:
    amount = _amount(facts, names)
    if not amount:
        return []
    minimum = facts.get("min_order_amount")
    return [
        sentence
        for sentence in (
            amount,
            (
                gettext("فقط برای سفارش‌های %(amount)s به بالا.") % {"amount": panel_toman(minimum)}
                if minimum
                else ""
            ),
            _limits(facts, wrong),
            _valid(facts, wrong),
            (
                ""
                if facts.get("is_active")
                else gettext("این کد خاموش است و مشتری نمی‌تواند از آن استفاده کند.")
            ),
        )
        if sentence
    ]
