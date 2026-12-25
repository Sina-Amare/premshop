"""How each order state reads and looks to the customer: its words, its tone and its icon,
and the one ranking that decides which state an order leads with. The order pages, the
account card, tracking, the invoice and the bot read it here, so they cannot disagree."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from django.utils import timezone
from django.utils.translation import gettext_lazy

from apps.catalog.models import Product
from apps.orders.models import OrderItem

if TYPE_CHECKING:
    from apps.payments.models import Refund

S = OrderItem.Status
REASON = OrderItem.CancelReason

# The five tones of docs/design-language.md, as the site's badge classes and icons.
BADGE = {"attention": "time", "progress": "progress", "done": "ok", "closed": "neutral",
         "problem": "danger"}  # fmt: skip
ICON = {"attention": "clock", "progress": "progress", "done": "check", "closed": "close",
        "problem": "alert"}  # fmt: skip
# The panel's light tones as an email's inline background, text and border: an email reads
# no stylesheet. A test keeps them equal to static/css/admin-experience.css.
EMAIL_TONES = {
    "attention": ("#fef6e7", "#92400e", "#f3d5a4"),
    "progress": ("#e7f6fa", "#155e75", "#a5dceb"),
    "done": ("#e9f7ee", "#166534", "#b1dfc0"),
    "closed": ("#f5f6f8", "#566170", "#dfe3e9"),
    "problem": ("#fdecec", "#991b1b", "#f3b9b9"),
}

# The customer's words and the tone, in ranking order: the customer's own moves first,
# then what went wrong, work in hand, what is finished, and what is closed.
STATES: dict[str, tuple[str, str]] = {
    "awaiting_input": ("در انتظار اطلاعات شما", "attention"),
    "unpaid": ("در انتظار پرداخت", "attention"),
    "refund_owed": ("در انتظار بازگشت وجه", "attention"),
    "late": ("تأخیر در تحویل", "problem"),
    "replacement": ("بررسی درخواست تعویض", "progress"),
    "queued": ("در حال آماده‌سازی", "progress"),
    "delivered": ("تحویل‌شده", "done"),
    "refunded": ("بازگشت وجه انجام شد", "closed"),
    "expired": ("پایان مهلت پرداخت", "closed"),
    # Red by the owner's choice (2026-11-11), yet last in the ranking: any other item says more.
    "cancelled": ("لغوشده", "problem"),
}
RANK = list(STATES)
# A cancellation asks nothing of anyone, so it keeps the cross rather than a delay's alert.
STATE_ICONS = {"cancelled": "close"}


def running_deadline(item: OrderItem) -> datetime | None:
    """The deadline a running delivery clock counts down to. A paused clock has none to
    show: its deadline moves by the length of the pause when the clock resumes."""
    return None if item.sla_paused_at is not None else item.due_at


def item_state(
    item: OrderItem, refund: Refund | None, unpaid_until: datetime, now: datetime
) -> str:
    """One item's state as the customer meets it. Whether money moved decides a cancelled
    item's words, read from its refund, never guessed from the reason."""
    if item.status == S.PENDING_PAYMENT:
        return "unpaid" if unpaid_until > now else "expired"
    if item.status == S.AWAITING_INPUT:
        return "awaiting_input"
    if item.status == S.QUEUED:
        due = running_deadline(item)
        return "late" if due is not None and due <= now else "queued"
    if item.status == S.REPLACEMENT_REQUESTED:
        return "replacement"
    if item.status == S.DELIVERED:
        return "delivered"
    if item.status == S.REFUNDED:
        return "refunded"
    if item.status != S.CANCELLED:
        raise ValueError(f"No customer state for item status {item.status!r}")
    if refund is not None:
        return "refund_owed" if refund.status == refund.Status.OWED else "refunded"
    return "expired" if item.cancel_reason == REASON.EXPIRED_UNPAID else "cancelled"


def panel_tone(item: OrderItem, state: str) -> str:
    """The tone of an item's pill in the panel, which shows the operator's own word for it: a
    cancelled item reads as cancelled whatever its refund, which carries a pill of its own."""
    return STATES["cancelled" if item.status == S.CANCELLED else state][1]


def lead_state(states: list[str]) -> str:
    return min(states, key=RANK.index) if states else "cancelled"


# The groups of the site's order list and the bot's lists, and the line an empty one shows.
# An order sits under the state it leads with, so a delivered product beside a refund still
# owed keeps its order in progress.
TABS: dict[str, tuple[str, str]] = {
    "unpaid": ("در انتظار پرداخت", "سفارشی در انتظار پرداخت ندارید."),
    "current": ("در جریان", "سفارشی در جریان ندارید."),
    "delivered": ("تحویل‌شده", "سفارش تحویل‌شده‌ای ندارید."),
    "cancelled": ("لغوشده", "سفارش لغوشده‌ای ندارید."),
}
_GROUP = {"unpaid": "unpaid", "delivered": "delivered", "refunded": "cancelled",
          "expired": "cancelled", "cancelled": "cancelled"}  # fmt: skip


def tab_of(lead: str) -> str:
    return _GROUP.get(lead, "current")


# The public tracking page reads statuses only, with no refund or clock behind them.
_TRACKING: dict[str, str] = {
    S.PENDING_PAYMENT: "unpaid",
    S.AWAITING_INPUT: "awaiting_input",
    S.QUEUED: "queued",
    S.REPLACEMENT_REQUESTED: "replacement",
    S.DELIVERED: "delivered",
    S.REFUNDED: "refunded",
}


def tracking_state(status: str, cancel_reason: str = "") -> str:
    if status == S.CANCELLED:
        return "expired" if cancel_reason == REASON.EXPIRED_UNPAID else "cancelled"
    if status not in _TRACKING:
        raise ValueError(f"No customer state for item status {status!r}")
    return _TRACKING[status]


def pill(state: str) -> dict[str, Any]:
    label, tone = STATES[state]
    icon = STATE_ICONS.get(state, ICON[tone])
    return {"state": state, "label": label, "tone": tone, "badge": BADGE[tone], "icon": icon}


_RENEWAL_WARRANTY = {
    Product.Warranty.DAYS_7.value: gettext_lazy("۷ روز پس از شروع دوره‌ی جدید"),
    Product.Warranty.DAYS_28.value: gettext_lazy("تا ۲۸ روز پس از شروع دوره‌ی جدید"),
}


def warranty_label(facts: Mapping[str, Any], *, renewal: bool) -> str:
    """The warranty as it was sold, named by the day its count starts."""
    warranty = facts.get("warranty") or ""
    if renewal and facts.get("duration_days") and warranty in _RENEWAL_WARRANTY:
        return str(_RENEWAL_WARRANTY[warranty])
    return str(dict(Product.Warranty.choices).get(warranty, ""))


def period_first_day(item: OrderItem, delivered: date) -> date:
    """The first day this purchase paid for: its warranty and its refund count from here.

    A renewal begins the day after the subscription it continues ends, so the days left on
    the old one are not days of this purchase. One delivered after that end begins at its
    delivery, like any other purchase.
    """
    bought = item.product_snapshot.get("duration_days")
    if item.renews_id is None or not bought or item.first_expires_on is None:
        return delivered
    continued = item.first_expires_on - timedelta(days=bought)
    # The same day also comes out when the old one had ended and this one counts from today.
    if continued == delivered and cast("OrderItem", item.renews).expires_at != delivered:
        return delivered
    return continued + timedelta(days=1) if continued >= delivered else delivered


def warranty_last_day(item: OrderItem) -> date | None:
    """The purchased claim deadline, kept when a replacement changes subscription dates."""
    if item.warranty_ends_on is not None:
        return item.warranty_ends_on
    if item.delivered_at is None:
        return None
    warranty = item.product_snapshot.get("warranty")
    if days := Product.Warranty.fixed_days(warranty):
        start = period_first_day(item, timezone.localdate(item.delivered_at))
        end = start + timedelta(days=days)
        return min(end, item.expires_at) if item.expires_at else end
    if warranty == Product.Warranty.FULL_PERIOD:
        return item.expires_at
    return None


def claim_pill(state: str) -> dict[str, Any]:
    base, label = {
        "open": ("replacement", STATES["replacement"][0]),
        "rejected": ("refunded", "درخواست تعویض رد شد"),
        "replaced": ("delivered", "محصول تعویض شد"),
    }[state]
    return {**pill(base), "state": f"claim_{state}", "label": label}


# What the operator does next, in the order the work is taken: the operator's own moves
# first, in the customer's ranking, then what waits on the customer. A finished or closed
# order needs nothing, and a lapsed payment window is the sweep's to close, not a task.
OPERATOR_ORDER = ["late", "replacement", "queued", "refund_owed", "awaiting_input", "unpaid"]


def operator_next(states: Iterable[str]) -> str | None:
    present = set(states)
    return next((state for state in OPERATOR_ORDER if state in present), None)
