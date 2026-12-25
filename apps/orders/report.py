"""The panel's order report: the money of a period, and its orders grouped as the customer
sees them, so anyone new to the panel can read the shop's state on one page."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import Count, Prefetch, QuerySet, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.orders import status as order_status
from apps.orders.models import Order, OrderItem
from apps.payments.models import Payment, Refund

TEHRAN = ZoneInfo("Asia/Tehran")
# The period's key, its tab label, and how many Tehran days it covers (None: since the start).
PERIODS: dict[str, tuple[Any, int | None]] = {
    "today": (_("امروز"), 1),
    "7": (_("۷ روز اخیر"), 7),
    "30": (_("۳۰ روز اخیر"), 30),
    "all": (_("از ابتدا"), None),
}
DEFAULT_PERIOD = "7"
# A group shows its newest orders; the rest stay a click away in the order list.
GROUP_ROWS = 50
# The customer's tabs group the orders; the panel names them in its own words.
GROUP_LABELS = {
    "unpaid": _("منتظر پرداخت"),
    "current": _("در جریان"),
    "delivered": _("تحویل‌داده‌شده"),
    "cancelled": _("لغوشده"),
}
SOLD = (
    OrderItem.Status.AWAITING_INPUT,
    OrderItem.Status.QUEUED,
    OrderItem.Status.REPLACEMENT_REQUESTED,
    OrderItem.Status.DELIVERED,
)


def period_start(key: str, now: datetime) -> datetime | None:
    days = PERIODS[key][1]
    if days is None:
        return None
    today = datetime.combine(timezone.localtime(now, TEHRAN).date(), time.min, TEHRAN)
    return today - timedelta(days=days - 1)


def money(start: datetime | None, orders: QuerySet[Order]) -> dict[str, Any]:
    """Payments verified and refunds sent in the period, and the refunds still owed now."""
    payments = Payment.objects.filter(status=Payment.Status.VERIFIED, order__in=orders)
    sent = Refund.objects.filter(status=Refund.Status.EXECUTED, order_item__order__in=orders)
    if start is not None:
        payments = payments.filter(verified_at__gte=start)
        sent = sent.filter(executed_at__gte=start)
    owed = Refund.objects.filter(status=Refund.Status.OWED, order_item__order__in=orders)
    totals = {
        name: rows.aggregate(total=Sum("amount"), count=Count("pk"))
        for name, rows in (("received", payments), ("sent", sent), ("owed", owed))
    }
    figures = {
        name: {"total": row["total"] or Decimal(0), "count": row["count"]}
        for name, row in totals.items()
    }
    figures["net"] = figures["received"]["total"] - figures["sent"]["total"]
    return figures


def grouped_orders(start: datetime | None, orders: QuerySet[Order]) -> list[dict[str, Any]]:
    """The period's orders under the state each leads with, newest first."""
    now = timezone.now()
    placed = (
        (orders.filter(created_at__gte=start) if start is not None else orders.all())
        .select_related("user")
        # The panel's own queryset may prefetch items its way; this one needs refunds too.
        .prefetch_related(None)
        .prefetch_related(
            Prefetch(
                "items", queryset=OrderItem.objects.defer("customer_input").select_related("refund")
            )
        )
    )
    groups: dict[str, list[Order]] = {key: [] for key in order_status.TABS}
    counts = dict.fromkeys(groups, 0)
    # In parts, and only the orders shown are kept: «از ابتدا» goes through every order there is.
    for order in placed.order_by("-created_at", "-pk").iterator(chunk_size=500):
        items = order.items.all()
        states = [
            order_status.item_state(
                item, getattr(item, "refund", None), order.unpaid_expires_at, now
            )
            for item in items
        ]
        group = order_status.tab_of(order_status.lead_state(states))
        # Past its time it still holds its stock, and its own pill says «منتظر پرداخت», until the
        # check cancels it.
        if any(item.status == OrderItem.Status.PENDING_PAYMENT for item in items):
            group = "unpaid"
        counts[group] += 1
        if counts[group] <= GROUP_ROWS:
            groups[group].append(order)
    return [
        {
            "key": key,
            "label": GROUP_LABELS[key],
            "count": counts[key],
            "orders": rows,
        }
        for key, rows in groups.items()
    ]


def top_products(start: datetime | None, orders: QuerySet[Order]) -> list[dict[str, Any]]:
    """What sold in the period: paid items by product, largest sales first."""
    items = OrderItem.objects.filter(order__in=orders, status__in=SOLD).only(
        "product_snapshot", "price_snapshot", "discount_share"
    )
    if start is not None:
        items = items.filter(order__created_at__gte=start)
    tally: dict[str, list[Any]] = defaultdict(lambda: [0, Decimal(0)])
    for item in items.iterator():
        row = tally[item.product_snapshot["name"]]
        row[0] += 1
        row[1] += item.price_snapshot - item.discount_share
    ranked = sorted(tally.items(), key=lambda pair: (-pair[1][1], pair[0]))
    return [{"name": name, "count": count, "amount": amount} for name, (count, amount) in ranked]
