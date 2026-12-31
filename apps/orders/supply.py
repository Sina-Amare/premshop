"""Where a product is bought: the supplier offers linked to its plan, for the delivery page.

The operator who delivers has to know which offer to order, from whom and at what price. The
link itself is made on the supply pages; here it is only read.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from apps.catalog.models import Plan, PlanWatchState, SupplierSnapshot
from apps.catalog.pricing import effective_price
from apps.core.formatting import panel_toman, to_panel_digits
from apps.core.panel_links import with_return_to
from apps.orders.models import SUPPLIER_HOLD, DiscountRedemption, Order, OrderItem
from apps.orders.services import refuse_ended_code

if TYPE_CHECKING:
    from apps.catalog.supplier_watch import PlanSupplySummary

# The one to buy from now and the next that has it; the rest are on the plan's own page.
SHOWN = 2
_TELEGRAM_NAME = re.compile(r"@?([A-Za-z]\w{3,31})", re.ASCII)


@dataclass(frozen=True)
class Source:
    """One linked offer: what to order, from whom, and whether it can be ordered now."""

    role: str
    # The one the plan is sold from now, and has it: what the operator buys unless told otherwise.
    is_current: bool
    supplier: str
    supplier_url: str
    # Where the supplier is written to: a Telegram name is a link, anything else is text.
    handle: str
    handle_url: str
    offer: str
    offer_url: str
    # Its address is the page to buy from, and its price is only what the operator typed.
    is_by_hand: bool
    # The supplier's own number for the offer, which its bot or site asks for.
    offer_id: str
    price: str
    estimate: str
    stock: str
    stock_tone: str
    state: str
    state_tone: str


def _handle_url(supplier: SupplierSnapshot) -> str:
    found = _TELEGRAM_NAME.fullmatch(supplier.handle.strip())
    if found is None or supplier.kind != SupplierSnapshot.Kind.TELEGRAM_BOT:
        return ""
    return f"https://t.me/{found[1]}"


def supply_of_order(plan: Plan) -> PlanSupplySummary | None:
    """From whom to buy for an order in hand. None without a supplier.

    The order is itself one of the plan's open orders, so none are kept back here: the last one a
    supplier has is there for this very order, while the next customer is sold from another.
    """
    # The supply pages import the panel's order pages in turn (catalog/dashboard.py).
    from apps.catalog import supplier_watch

    links = list(supplier_watch.plan_links([plan.pk]))
    if not links:
        return None
    rate = supplier_watch.usdt_rate_of(supplier_watch.get_watch_settings())
    return supplier_watch.evaluate_plan_supply(
        plan, links, usdt_rate_toman=rate, state=getattr(plan, "watch_state", None), reserved=0
    )


def delivery_note(plan: Plan, supply: PlanSupplySummary | None) -> str:
    """The operator's own note on delivering it, that of the supplier to buy from before others."""
    ev = supply.current_eval if supply is not None else None
    terms = plan.terms_from(ev.link.terms) if ev is not None else plan.terms
    return terms.delivery_template


def plan_sources(supply: PlanSupplySummary | None, back: str) -> tuple[list[Source], int]:
    """The offer to buy now and the next one after it, and how many offers the plan has in all."""
    from apps.catalog import supplier_feed, supplier_offers_admin, supplier_watch
    from apps.catalog.supplier_watch_admin import _quote_display

    if supply is None:
        return [], 0
    rate = supplier_watch.usdt_rate_of(supplier_watch.get_watch_settings())
    places = {ev.link.pk: place for place, ev in enumerate(supply.link_evals)}
    ready = {ev.link.pk for ev in supply.ready_backups}
    in_use = supply.current_eval.link.pk if supply.current_eval is not None else None
    # What the operator buys first, then what stands in for it, each in the order they are taken.
    evals = sorted(supply.preferred, key=lambda ev: (ev.link.pk != in_use, ev.link.pk not in ready))
    sources = []
    for ev in evals[:SHOWN]:
        item, supplier = ev.item, ev.supplier
        state = supplier_watch.link_state(ev)
        estimate = supplier_watch.offer_cost(item, rate)
        # An offer the supplier no longer lists still holds the last stock it had.
        stock_status = "out_of_stock" if item.left_its_list else item.stock_status
        stock: Any = supplier_feed.STOCK_LABELS.get(
            stock_status, supplier_feed.STOCK_LABELS["unknown"]
        )
        if stock_status == "in_stock" and item.available is not None:
            stock = gettext("%(count)s موجود") % {"count": to_panel_digits(f"{item.available:,}")}
        sources.append(
            Source(
                role=(
                    gettext("تأمین‌کننده")
                    if supply.plan.buys_cheapest
                    else (
                        gettext("تأمین‌کننده‌ی جایگزین")
                        if places[ev.link.pk]
                        else gettext("تأمین‌کننده‌ی اصلی")
                    )
                ),
                is_current=ev.link.pk == in_use and ev.usable,
                supplier=supplier.label,
                supplier_url=with_return_to(
                    reverse("admin:catalog_product_supplier_detail", args=[supplier.key]), back
                ),
                handle=supplier.handle,
                handle_url=_handle_url(supplier),
                offer=item.name,
                offer_url=item.purchase_url
                or with_return_to(supplier_offers_admin.offer_url(item.pk), back),
                is_by_hand=item.is_by_hand,
                offer_id="" if item.is_by_hand else item.product_id,
                price=_quote_display(item),
                estimate=(
                    panel_toman(estimate)
                    if estimate is not None and item.price_currency != supplier_feed.TOMAN
                    else ""
                ),
                stock=str(stock),
                stock_tone="problem" if stock_status == "out_of_stock" else "",
                state=str(state.label),
                state_tone=state.tone,
            )
        )
    return sources, len(supply.link_evals)


def _ordered_as(item: OrderItem) -> dict[str, str]:
    """The names it was ordered under, as the rest of the page has them."""
    bought = item.product_snapshot
    return {
        "product": f"\u2068{bought['name']}\u2069",
        "plan": f"\u2068{bought['plan_title']}\u2069",
    }


def _stock_left(plan: Plan, *, keeps_own: bool) -> int | None:
    own = None if keeps_own else plan.stock_quantity
    # A sale stopped for its cost also reads as none left, and that has a note of its own.
    state = getattr(plan, "watch_state", None)
    if state is not None and state.supply_state == PlanWatchState.SupplyState.STOPPED_FOR_LOSS:
        return own
    return plan.supplier_stock if own is None else plan.stock_left


def short_since_released(order: Order, items: Sequence[OrderItem]) -> list[str]:
    """An order that waits for its money keeps the shop's own units, but its suppliers' for two
    hours only, and a cancelled one gave all back. Others may have bought them since."""
    is_cancelled = order.cancelled_at is not None
    if not is_cancelled and order.created_at > timezone.now() - SUPPLIER_HOLD:
        return []
    units = Counter(item.plan_id for item in items)
    notes = []
    for item in {item.plan_id: item for item in items}.values():
        left = _stock_left(item.plan, keeps_own=not is_cancelled)
        if left is not None and left < units[item.plan_id]:
            text = gettext(
                "موجودی %(product)s، %(plan)s برای این سفارش کافی نیست. اگر "
                "نمی‌توانید تهیه‌اش کنید، خرید را لغو کنید و پول مشتری را برگردانید."
            )
            notes.append(text % _ordered_as(item))
    return notes


def _cost_note(item: OrderItem, cost: Decimal | int, paid: Decimal) -> str:
    text = gettext(
        "قیمت تأمین %(product)s، %(plan)s الان %(cost)s است، ولی مشتری آن را به قیمت"
        " %(paid)s سفارش داده است."
    )
    return text % (_ordered_as(item) | {"cost": panel_toman(cost), "paid": panel_toman(paid)})


def old_terms(order: Order, items: Sequence[OrderItem]) -> list[str]:
    """What a cancelled order would be sold under that a new one would not: it keeps its price
    and its discount, and nothing says how long ago it was placed."""
    notes = []
    today = sum((effective_price(item.plan) for item in items), Decimal(0))
    if today > order.subtotal:
        text = gettext(
            "جمع محصولات این سفارش با قیمت امروز %(today)s می‌شود و با قیمت روز سفارش %(then)s"
            " است. مشتری همان قیمت روز سفارش را می‌پردازد."
        )
        notes.append(text % {"today": panel_toman(today), "then": panel_toman(order.subtotal)})
    for item in {item.plan_id: item for item in items}.values():
        # A plan with suppliers has this note from moved_since_ordered.
        if (
            item.plan.cost_price > max(item.paid_amount, item.cost_snapshot)
            and not item.plan.supplier_links.exists()
        ):
            notes.append(_cost_note(item, item.plan.cost_price, item.paid_amount))
    use = (
        DiscountRedemption.objects.select_related("discount_code")
        .filter(order=order, released_at__isnull=False)
        .first()
    )
    if use is not None:
        try:
            refuse_ended_code(use.discount_code, order.user_id, timezone.now())
        except ValidationError:
            text = gettext(
                "این مشتری دیگر نمی‌تواند از کد تخفیف %(code)s استفاده کند، ولی این سفارش هنوز"
                " تخفیف آن را دارد."
            )
            notes.append(text % {"code": f"\u2068{use.discount_code.code}\u2069"})
    return notes


def moved_since_ordered(items: Iterable[OrderItem]) -> list[str]:
    """What an order in hand can no longer count on, said before its money is taken and before
    it is bought: a supplier that has it, and a cost below what this customer pays."""
    from apps.catalog import supplier_watch

    ordered: dict[int, list[OrderItem]] = {}
    for item in items:
        ordered.setdefault(item.plan_id, []).append(item)
    links: dict[int, list[Any]] = {}
    for link in supplier_watch.plan_links(ordered):
        links.setdefault(link.plan_id, []).append(link)
    if not links:
        return []
    rate = supplier_watch.usdt_rate_of(supplier_watch.get_watch_settings())
    notes = []
    for plan_id, linked in links.items():
        units = ordered[plan_id]
        plan, state = units[0].plan, getattr(units[0].plan, "watch_state", None)
        supply = supplier_watch.evaluate_plan_supply(
            # Its own units are what the supplier's stock is for, so only the others count.
            plan,
            linked,
            usdt_rate_toman=rate,
            state=state,
            reserved=len(units) - 1,
        )
        paid = min(item.paid_amount for item in units)
        # A loss the operator has agreed to is no news.
        covered = max(paid, (state.accepted_cost if state else None) or 0)
        if supply.supply_state == supplier_watch.OUT_OF_STOCK:
            text = (
                gettext("الان هیچ تأمین‌کننده‌ای %(product)s، %(plan)s را ندارد.")
                if supply.waiting_eval is None
                else gettext("الان هیچ تأمین‌کننده‌ی تأییدشده‌ای %(product)s، %(plan)s را ندارد.")
            )
            notes.append(text % _ordered_as(units[0]))
        elif supply.is_decided and supply.cost is not None and supply.cost > covered:
            notes.append(_cost_note(units[0], supply.cost, paid))
    return notes
