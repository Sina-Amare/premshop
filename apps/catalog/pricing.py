"""One price rule, one function.

Every price the shop shows or charges — a catalog card, the product page, a
cart line, the checkout summary, the snapshot written onto an order — comes
through here. A promotion is a *pricing fact* with a window, not a discount row:
it needs no code, no redemption record and no order column (ADR-0021).

Duplicating this comparison anywhere else is the bug this module exists to
prevent. If a price is being computed and this function is not in the call
stack, that is the defect.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from apps.catalog.models import Plan


THOUSAND = Decimal("1E3")
TEN_THOUSAND = Decimal("1E4")
# The largest whole thousand a price column holds.
MAX_PRICE = Decimal("999999999000")


def with_least_profit(plan: Plan, price: Decimal, cost: Decimal | int) -> Decimal:
    """``price`` where it leaves the plan's least profit over ``cost``, else the next 1,000 toman
    that does."""
    if plan.min_profit is None or price >= cost + plan.min_profit:
        return price
    asked = (cost + plan.min_profit).quantize(THOUSAND, rounding=ROUND_CEILING)
    # Through int: quantize answers «3.300E+6», which is no price for a page or a script.
    return max(price, min(Decimal(int(asked)), MAX_PRICE))


def effective_price(
    plan: Plan, at: datetime | None = None, *, cost: Decimal | int | None = None
) -> Decimal:
    """The promotional price while its window is open, otherwise the list price, and either one
    raised where it leaves less than the plan's least profit.

    A raise that lasts is in `sale_price` already (`supplier_watch._follow`, `Plan.save`). One for
    the time being is only here, so it ends with its cost (`Plan.cost_before_stopgap`). ``cost``
    asks what the price would be at another cost.

    An absent bound is open-ended: no start means "already started", no end
    means "until further notice". The window is half-open — a promotion that
    ends at 10:00 is over at 10:00, not at 10:00:59.
    """
    price = plan.sale_price
    if plan.promo_price is not None and plan.promo_window_open_at(at):
        price = plan.promo_price
    if cost is None:
        cost = plan.cost_price
    # A raised discount goes up in whole thousands, and may not pass the price it is a discount of.
    return min(with_least_profit(plan, one, cost) for one in (price, plan.sale_price))


def is_dearer_for_now(plan: Plan, price: Decimal) -> bool:
    """Whether ``price``, as the site asks it, comes down when the supplier that stands in goes."""
    before = plan.cost_before_stopgap
    return before is not None and before < plan.cost_price and price > plan.sale_price


def usdt_rate(plans: Iterable[Plan]) -> Decimal | None:
    """The shop's Tether rate, read only where one of `plans` has a price in dollars."""
    from apps.catalog.models import SupplierSettings

    if not any(plan.official_price_usd for plan in plans):
        return None
    rates = SupplierSettings.objects.filter(pk=1).values_list("usdt_rate_toman", flat=True)
    return rates.first()


def official_toman(plan: Plan, rate: Decimal | None, at: datetime | None = None) -> Decimal | None:
    """What the maker asks for the plan, in toman to the nearest 10,000. None where the price or
    the rate is unknown, and where a customer pays no less than that here."""
    if not plan.official_price_usd or not rate:
        return None
    exact = plan.official_price_usd * rate
    toman = Decimal(int(exact.quantize(TEN_THOUSAND, rounding=ROUND_HALF_UP)))
    return toman if min(exact, toman) > effective_price(plan, at) else None


class MonthlyPrice(NamedTuple):
    price: Decimal  # a month, to the nearest 1,000 toman
    saving: int | None  # whole percent below the one-month plan, when at least 1


def monthly_price(
    plan: Plan, plans: Iterable[Plan], at: datetime | None = None
) -> MonthlyPrice | None:
    """What a plan of two months or more comes to a month, and how much less
    that is than the cheapest one-month plan among `plans` that can be bought.

    The saving is measured on the unrounded monthly figure and floored, so it
    never claims more than the two prices on the page show.
    """
    if plan.duration_days is None or plan.duration_days < 60:
        return None
    exact = Decimal(effective_price(plan, at)) / round(plan.duration_days / 30)
    price = exact.quantize(THOUSAND, rounding=ROUND_HALF_UP)
    if not price:
        return None
    month = min(
        (
            effective_price(other, at)
            for other in plans
            if other.is_in_stock and 25 <= (other.duration_days or 0) <= 35
        ),
        default=None,
    )
    saving = math.floor((1 - exact / month) * 100) if month else 0
    return MonthlyPrice(price, saving if saving >= 1 else None)
