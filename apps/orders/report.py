"""The panel's order report: the money of a period, and its orders grouped as the customer
sees them, so anyone new to the panel can read the shop's state on one page."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import Count, F, Prefetch, QuerySet, Sum
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.orders import status as order_status
from apps.orders.models import Order, OrderItem
from apps.payments.models import Payment, Refund, ReturnedTransfer, UnmatchedMoney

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
    "unpaid": _("در انتظار پرداخت"),
    "current": _("در جریان"),
    "delivered": _("تحویل‌شده"),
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
    """What came in and went out in the period, as the daily bank check counts it, and what the
    shop still owes now."""
    payments = Payment.objects.filter(status=Payment.Status.VERIFIED, order__in=orders)
    sent = Refund.objects.filter(status=Refund.Status.EXECUTED, order_item__order__in=orders)
    first_sent = ReturnedTransfer.objects.filter(refund__order_item__order__in=orders)
    returned = first_sent
    listed = UnmatchedMoney.objects.exclude(status=UnmatchedMoney.Status.MISTAKE)
    used = listed.filter(payment__order__in=orders)
    arrived, sent_back = listed, listed.filter(status=UnmatchedMoney.Status.RETURNED)
    if start is not None:
        payments = payments.filter(verified_at__gte=start)
        sent = sent.filter(executed_at__gte=start)
        first_sent = first_sent.filter(executed_at__gte=start)
        returned = returned.filter(returned_on__gte=start.date())
        arrived = arrived.filter(arrived_on__gte=start.date())
        used = used.filter(payment__verified_at__gte=start)
        sent_back = sent_back.filter(returned_on__gte=start.date())
    owed = Refund.objects.filter(status=Refund.Status.OWED, order_item__order__in=orders)

    def figure(*parts: QuerySet[Any]) -> dict[str, Any]:
        rows = [part.aggregate(total=Sum("amount"), count=Count("pk")) for part in parts]
        return {
            "total": sum((row["total"] or 0 for row in rows), Decimal(0)),
            "count": sum(row["count"] for row in rows),
        }

    figures: dict[str, Any] = {
        "received": figure(payments),
        # A transfer that came back went out all the same.
        "sent": figure(sent, first_sent),
        "returned": figure(returned),
        "arrived": figure(arrived),
        # Counted by its payment as well, on that payment's day.
        "used": figure(used),
        "sent_back": figure(sent_back),
        "owed": figure(owed),
        "unmatched": figure(listed.filter(status=UnmatchedMoney.Status.OPEN)),
    }
    into, out = ("received", "returned", "arrived"), ("sent", "used", "sent_back")
    figures["net"] = sum((figures[name]["total"] for name in into), Decimal(0)) - sum(
        (figures[name]["total"] for name in out), Decimal(0)
    )
    figures["debt"] = figures["owed"]["total"] + figures["unmatched"]["total"]
    return figures


def grouped_orders(start: datetime | None, orders: QuerySet[Order]) -> list[dict[str, Any]]:
    """The period's orders under the state each leads with, newest first."""
    now = timezone.now()
    # The panel's own queryset may prefetch items its way; this page needs refunds too.
    placed = orders.select_related(None).prefetch_related(None)
    if start is not None:
        placed = placed.filter(created_at__gte=start)
    items = OrderItem.objects.defer("customer_input").select_related("refund")
    groups: dict[str, list[int]] = {key: [] for key in order_status.TABS}
    # Every order of the period is looked at, in parts and without what each unit was sold as;
    # only the ones shown are read whole.
    for order in (
        placed.order_by("-created_at", "-pk")
        .prefetch_related(Prefetch("items", queryset=items.defer("product_snapshot")))
        .iterator(chunk_size=500)
    ):
        states = [
            order_status.item_state(
                item, getattr(item, "refund", None), order.unpaid_expires_at, now
            )
            for item in order.items.all()
        ]
        group = order_status.tab_of(order_status.lead_state(states))
        # Past its time it still holds its stock, and its own pill says «در انتظار پرداخت», until the
        # check cancels it.
        if any(item.status == OrderItem.Status.PENDING_PAYMENT for item in order.items.all()):
            group = "unpaid"
        groups[group].append(order.pk)
    whole = (
        placed.select_related("user")
        .prefetch_related(Prefetch("items", queryset=items))
        .in_bulk([pk for pks in groups.values() for pk in pks[:GROUP_ROWS]])
    )
    return [
        {
            "key": key,
            "label": GROUP_LABELS[key],
            "count": len(pks),
            "orders": [whole[pk] for pk in pks[:GROUP_ROWS] if pk in whole],
        }
        for key, pks in groups.items()
    ]


def top_products(start: datetime | None, orders: QuerySet[Order]) -> list[dict[str, Any]]:
    """What sold in the period: paid items by product, largest sales first."""
    items = OrderItem.objects.filter(order__in=orders, status__in=SOLD)
    if start is not None:
        items = items.filter(order__created_at__gte=start)
    rows: Any = (
        items.values(name=KeyTextTransform("name", "product_snapshot"))
        .annotate(count=Count("pk"), amount=Sum(F("price_snapshot") - F("discount_share")))
        .order_by("-amount", "name")
    )
    return list(rows)
