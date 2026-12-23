"""Where a product is bought: the supplier offers linked to its plan, for the delivery page.

The operator who delivers has to know which offer to order, from whom and at what price. The
link itself is made and confirmed on the supply pages; here it is only read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from django.db.models import prefetch_related_objects
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from apps.catalog.models import Plan, PlanSupplierLink, SupplierSettings, SupplierSnapshot
from apps.core.formatting import panel_toman, to_panel_digits
from apps.core.panel_links import with_return_to

# The main supplier and the one that stands in for it; the rest are on the plan's own page.
SHOWN = 2
_TELEGRAM_NAME = re.compile(r"@?([A-Za-z]\w{3,31})", re.ASCII)


@dataclass(frozen=True)
class Source:
    """One linked offer: what to order, from whom, and whether it can be ordered now."""

    role: str
    supplier: str
    supplier_url: str
    # Where the supplier is written to: a Telegram name is a link, anything else is text.
    handle: str
    handle_url: str
    offer: str
    offer_url: str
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


def plan_sources(plan: Plan, back: str) -> tuple[list[Source], int]:
    """The plan's main offer and its first stand-in, and how many offers it has in all."""
    # The supply pages import the panel's order pages in turn (catalog/dashboard.py).
    from apps.catalog import supplier_feed, supplier_offers_admin, supplier_watch
    from apps.catalog.supplier_watch_admin import _quote_display

    links = list(
        PlanSupplierLink.objects.filter(plan=plan)
        .select_related("supplier_item__supplier")
        # The last raw answer and the logo are the heaviest columns, and nothing here reads them.
        .defer("supplier_item__supplier__items", "supplier_item__supplier__avatar_data")
        .order_by("priority", "id")
    )
    if not links:
        return [], 0
    # Each offer is compared with the same promises to the customer: read once for all of them.
    prefetch_related_objects([plan], "product__specs", "product__sections")
    settings = SupplierSettings.objects.filter(pk=1).first() or SupplierSettings(pk=1)
    rate = int(settings.usdt_rate_toman) if settings.usdt_rate_toman is not None else None
    now = timezone.now()
    sources = []
    for place, link in enumerate(links[:SHOWN]):
        item, supplier = link.supplier_item, link.supplier_item.supplier
        state = supplier_watch.link_state(
            supplier_watch.evaluate_link_usability(link, plan, now=now)
        )
        estimate = (
            supplier_feed.estimate_toman(str(item.usd_equivalent_price), rate)
            if item.usd_equivalent_price is not None and rate is not None
            else None
        )
        # An offer the supplier no longer lists still holds the last stock it had.
        stock_status = item.stock_status if item.is_active else "out_of_stock"
        stock: Any = supplier_feed.STOCK_LABELS.get(
            stock_status, supplier_feed.STOCK_LABELS["unknown"]
        )
        if stock_status == "in_stock" and item.available is not None:
            stock = gettext("%(count)s موجود") % {"count": to_panel_digits(f"{item.available:,}")}
        sources.append(
            Source(
                role=gettext("تأمین‌کننده‌ی جایگزین") if place else gettext("تأمین‌کننده‌ی اصلی"),
                supplier=supplier.label,
                supplier_url=with_return_to(
                    reverse("admin:catalog_product_supplier_detail", args=[supplier.key]), back
                ),
                handle=supplier.handle,
                handle_url=_handle_url(supplier),
                offer=item.name,
                offer_url=with_return_to(supplier_offers_admin.offer_url(item.pk), back),
                offer_id=item.product_id,
                price=_quote_display(item),
                estimate=panel_toman(estimate) if estimate is not None else "",
                stock=str(stock),
                stock_tone="problem" if stock_status == "out_of_stock" else "",
                state=str(state.label),
                state_tone=state.tone,
            )
        )
    return sources, len(links)
