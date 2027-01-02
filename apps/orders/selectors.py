"""Customer purchase facts and a smaller public tracking projection."""

from collections import Counter
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import ceil
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db.models import (
    Case,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Product
from apps.orders import status as order_status
from apps.orders.models import ClaimDetail, Delivery, Order, OrderItem, OrderItemEvent
from apps.orders.services import renewed_items
from apps.payments.models import Payment, Refund

S = OrderItem.Status
_LABELS = dict(S.choices)
# States that still owe the customer something; the account page leads with the most urgent.
# A refused replacement request leads its order this long; its answer stays with the request.
ANSWER_LEADS = timedelta(days=7)
_OPEN = {"awaiting_input", "unpaid", "refund_owed", "late", "replacement", "queued"}
# The history's words, by the move an event records: the item's status before and after.
_MOVES: dict[tuple[str | None, str], str] = {
    (S.PENDING_PAYMENT, S.QUEUED): "پرداخت تأیید شد",
    (S.PENDING_PAYMENT, S.AWAITING_INPUT): "پرداخت تأیید شد",
    (S.QUEUED, S.PENDING_PAYMENT): "ثبت اشتباه پرداخت اصلاح شد",
    (S.AWAITING_INPUT, S.PENDING_PAYMENT): "ثبت اشتباه پرداخت اصلاح شد",
    (S.AWAITING_INPUT, S.QUEUED): "اطلاعات فعال‌سازی رسید",
    (S.QUEUED, S.QUEUED): "زمان تحویل تغییر کرد",
    (S.REFUNDED, S.CANCELLED): "بانک پول را به ما برگرداند",
}
# An item's latest move: when a replacement was asked for, and whether the answer was no.
_LAST_MOVE = (
    OrderItemEvent.objects.filter(order_item_id=OuterRef("pk"))
    .exclude(from_status=F("to_status"))
    .order_by("-created_at", "-pk")
)
_ARRIVALS: dict[str, str] = {
    S.PENDING_PAYMENT: "سفارش ثبت شد",
    S.QUEUED: "پرداخت تأیید شد",
    S.AWAITING_INPUT: "اطلاعات فعال‌سازی درخواست شد",
    S.DELIVERED: "تحویل شد",
    S.REPLACEMENT_REQUESTED: "درخواست تعویض ثبت شد",
    S.CANCELLED: "لغو شد",
    S.REFUNDED: "بازگشت وجه انجام شد",
}


def current_unpaid_order(user: User) -> Order | None:
    pending = OrderItem.objects.filter(
        order_id=OuterRef("pk"), status=OrderItem.Status.PENDING_PAYMENT
    )
    return (
        Order.objects.filter(user_id=user.pk, unpaid_expires_at__gt=timezone.now())
        .filter(Exists(pending))
        .order_by("pk")
        .first()
    )


def item_numbers(order_ids: Iterable[int]) -> dict[int, int]:
    """Each item's place in its order, from 1: the panel's «محصول n», where a database id would
    mean nothing to the operator. Items are never added to a placed order, so a place holds."""
    numbers: dict[int, int] = {}
    count: Counter[int] = Counter()
    items = OrderItem.objects.filter(order_id__in=set(order_ids)).order_by("order_id", "pk")
    for pk, order_id in items.values_list("pk", "order_id"):
        count[order_id] += 1
        numbers[pk] = count[order_id]
    return numbers


def customer_orders(user: User) -> QuerySet[Order]:
    return Order.objects.filter(user_id=user.pk).prefetch_related(
        Prefetch(
            "items",
            queryset=OrderItem.objects.select_related("plan__product", "refund")
            .only(
                "pk",
                "order_id",
                "price_snapshot",
                "product_snapshot",
                "status",
                "created_at",
                "paid_at",
                "due_at",
                "sla_paused_at",
                "input_requested_at",
                "input_notice",
                "input_question",
                "input_cancel_on",
                "cancel_reason",
                "delivered_at",
                "expires_at",
                "warranty_ends_on",
                "renews",
                "plan",
                # What the renewal offer and the review's product link read on every item.
                "plan__is_available",
                "plan__stock_quantity",
                "plan__supplier_stock",
                "plan__max_quantity",
                "plan__renewable",
                "plan__product",
                "plan__product__name",
                "plan__product__slug",
                "plan__product__status",
                "plan__product__renewable",
                "plan__product__image",
                "plan__product__brand_colour",
                "refund__order_item",
                "refund__amount",
                "refund__status",
                "refund__executed_at",
            )
            .annotate(
                moved_from=Subquery(_LAST_MOVE.values("from_status")[:1]),
                moved_at=Subquery(_LAST_MOVE.values("created_at")[:1]),
                moved_by=Subquery(_LAST_MOVE.values("pk")[:1]),
                claim_reason=Subquery(
                    OrderItemEvent.objects.filter(
                        order_item_id=OuterRef("pk"), to_status=S.REPLACEMENT_REQUESTED
                    )
                    .order_by("-pk")
                    .values("claim_reason")[:1]
                ),
                latest_event_id=Subquery(
                    OrderItemEvent.objects.filter(order_item_id=OuterRef("pk"))
                    .order_by("-pk")
                    .values("pk")[:1]
                ),
            )
            .annotate(
                # A rejection always carries the operator's note and a replacement never does,
                # also after retention has deleted every delivered set.
                moved_to_new_set=Exists(
                    OrderItemEvent.objects.filter(pk=OuterRef("moved_by"), note="")
                ),
                kept_sets=Exists(Delivery.objects.filter(order_item_id=OuterRef("pk"))),
                renewed=Exists(renewed_items().filter(pk=OuterRef("pk"))),
            )
            .order_by("pk"),
        ),
        Prefetch(
            "payments",
            queryset=Payment.objects.filter(status=Payment.Status.VERIFIED).only(
                "pk", "order_id", "amount", "verified_at"
            ),
            to_attr="verified_payments",
        ),
    )


def order_lead(order: Order, now: datetime) -> str:
    """The state an order leads with, ranked as on its page, without building the page."""
    return order_status.lead_state(
        [
            order_status.item_state(
                item, getattr(item, "refund", None), order.unpaid_expires_at, now
            )
            for item in order.items.all()
        ]
    )


def current_order(user: User) -> Order | None:
    """The order the customer most needs to hear about: the highest-ranked open state,
    the newest first among equals."""
    still_open = OrderItem.objects.filter(order_id=OuterRef("pk")).filter(
        Q(status__in=[S.PENDING_PAYMENT, S.AWAITING_INPUT, S.QUEUED, S.REPLACEMENT_REQUESTED])
        | Q(refund__status=Refund.Status.OWED)
    )
    best: tuple[int, Order] | None = None
    for order in customer_orders(user).filter(Exists(still_open)).order_by("-pk"):
        state = customer_summary(order)["lead"]["state"]
        rank = order_status.RANK.index(state)
        if state in _OPEN and (best is None or rank < best[0]):
            best = (rank, order)
    return best[1] if best else None


def grouped_items(
    items: Iterable[OrderItem], states: dict[int, str] | None = None, by_deadline: bool = False
) -> list[dict[str, Any]]:
    """Lines by category. With `states`, each line also carries the customer's facts:
    its pill, refund, delivery time, delivery and subscription dates and warranty.
    `by_deadline` is for a list that prints each queued or late line's delivery time."""
    categories: dict[tuple[Any, str], dict[str, Any]] = {}
    for item in items:
        facts = item.product_snapshot
        state = states.get(item.pk) if states is not None else None
        dated = by_deadline and state in ("queued", "late")
        key = _line_key(item, dated) if states is not None else None
        category = (facts.get("category_id"), facts.get("category_name") or "موارد سفارش")
        group = categories.setdefault(category, {"name": category[1], "lines": []})
        line = next(
            (
                existing
                for existing in group["lines"]
                if existing["facts"] == facts
                and existing["price"] == item.price_snapshot
                and existing["status"] == item.status
                and existing["state"] == state
                and existing["key"] == key
            ),
            None,
        )
        if line is None:
            pill = order_status.pill(state) if state else None
            line = {
                "facts": facts,
                "product": item.plan.product if item.plan_id else None,
                "item": item,
                "quantity": 0,
                "price": item.price_snapshot,
                "amount": Decimal(0),
                "status": item.status,
                "state": state,
                "key": key,
                "pill": pill,
                "status_label": pill["label"] if pill else str(_LABELS[item.status]),
                "warranty": order_status.warranty_label(facts, renewal=item.renews_id is not None),
                "delivery": str(
                    dict(Product.DeliveryType.choices).get(facts.get("delivery_type"), "")
                ),
                "refund": Decimal(0),
                "refunded_at": None,
                "due_at": None,
                "delivered_at": None,
                "expires_at": None,
                "warranty_end": None,
            }
            group["lines"].append(line)
        line["quantity"] += 1
        line["amount"] += item.price_snapshot
        if states is not None:
            _add_customer_facts(line, item)
    return list(categories.values())


def _day(moment: datetime | None) -> date | None:
    return timezone.localdate(moment) if moment else None


def _line_key(item: OrderItem, deadline: bool = False) -> tuple[Any, ...]:
    """Units merge into one line only when every fact the line prints is the same; with
    `deadline`, that includes the delivery time, which prints to the minute."""
    refund = getattr(item, "refund", None)
    sent = refund.executed_at if refund is not None else None
    due = order_status.running_deadline(item) if deadline else None
    shown = due.replace(second=0, microsecond=0) if due else None
    return (_day(item.delivered_at), item.expires_at, item.cancel_reason, _day(sent), shown)


def _add_customer_facts(line: dict[str, Any], item: OrderItem) -> None:
    refund = getattr(item, "refund", None)
    if refund is not None:
        line["refund"] += refund.amount
        if refund.executed_at and (
            line["refunded_at"] is None or refund.executed_at > line["refunded_at"]
        ):
            line["refunded_at"] = refund.executed_at
    due = order_status.running_deadline(item)
    if due and (line["due_at"] is None or due > line["due_at"]):
        line["due_at"] = due
    line["delivered_at"] = line["delivered_at"] or item.delivered_at
    line["expires_at"] = line["expires_at"] or item.expires_at
    line["warranty_end"] = line["warranty_end"] or order_status.warranty_last_day(item)


def customer_summary(order: Order) -> dict[str, Any]:
    items = list(order.items.all())
    now = timezone.now()
    refunds = {item.pk: getattr(item, "refund", None) for item in items}
    states = {
        item.pk: order_status.item_state(item, refunds[item.pk], order.unpaid_expires_at, now)
        for item in items
    }
    lead = order_status.lead_state(list(states.values()))
    statuses = {item.status for item in items}
    groups = grouped_items(items, states)
    card = _card(order, lead, [item for item in items if states[item.pk] == lead], refunds)
    # Each line prints its own dates when the card's one date cannot speak for all.
    line_facts = len(set(states.values())) > 1 or not card["uniform"]
    purchase_groups = grouped_items(items, states, by_deadline=True) if line_facts else groups
    return {
        "order": order,
        "status": order_status.pill(lead)["label"],
        "lead": order_status.pill(lead),
        "mixed_status": len(set(states.values())) > 1,
        "line_facts": line_facts,
        "groups": groups,
        # Only the purchase section prints a line's delivery time, so only its lines
        # split units by it; every other list keeps one row per product.
        "purchase_groups": purchase_groups,
        # The same lines without their categories, what waits for the customer first.
        "lines": sorted(
            (line for group in purchase_groups for line in group["lines"]),
            key=lambda line: order_status.RANK.index(line["state"]),
        ),
        # Each product once with how many were bought, for a list's row.
        "products": _products(items),
        "steps": _steps(order, set(states.values()), card),
        # One refund line's amount is already the card's heading and a totals row.
        "refund_lines": sum(
            line["state"] in ("refund_owed", "refunded")
            for group in groups
            for line in group["lines"]
        ),
        # Past its deadline an unpaid order is the sweep's to expire, not the buyer's to cancel.
        "can_cancel": bool(items)
        and S.PENDING_PAYMENT in statuses
        and statuses <= {S.PENDING_PAYMENT, S.CANCELLED}
        and order.unpaid_expires_at > now,
        # What the customer should know first: the order page and the bot's panel lead with it.
        "card": card,
        "money": _money(order, refunds),
    }


def _products(items: list[OrderItem]) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for item in items:
        name = item.product_snapshot.get("name", "")
        product = item.plan.product if item.plan_id else None
        found.setdefault(name, {"name": name, "product": product, "count": 0})["count"] += 1
    return list(found.values())


def _card(
    order: Order, lead: str, items: list[OrderItem], refunds: dict[int, Refund | None]
) -> dict[str, Any]:
    card: dict[str, Any] = {
        **order_status.pill(lead),
        "products": _names(items),
        "deadline": order.unpaid_expires_at,
        "total": order.total_amount,
        "cancelled_at": order.cancelled_at,
        "reason": "",
        "reasons": [],
        "paid": False,
        "uniform": True,
        "in_warranty": False,
        "rejected_at": None,
        "replaced_at": None,
        "count": len(items),
    }
    if items:
        card.update(_card_facts(lead, items, refunds))
    # Writing to support is the action only here; elsewhere support waits in its disclosure.
    card["contact"] = (
        lead in {"unpaid", "awaiting_input", "refund_owed", "late"}
        or (lead == "delivered" and (card["in_warranty"] or card["rejected_at"] is not None))
        or (
            lead == "cancelled"
            and card["reason"] == OrderItem.CancelReason.OPERATOR
            and not card["paid"]
        )
    )
    return card


def _names(items: Iterable[OrderItem]) -> list[str]:
    return list(dict.fromkeys(item.product_snapshot.get("name", "") for item in items))


def _card_facts(
    lead: str, items: list[OrderItem], refunds: dict[int, Refund | None]
) -> dict[str, Any]:
    rows = [refund for item in items if (refund := refunds[item.pk]) is not None]
    ends = [order_status.warranty_last_day(item) for item in items]
    by_reason: dict[str, list[str]] = {}
    for item in items:
        names = by_reason.setdefault(item.cancel_reason or "", [])
        if (name := item.product_snapshot.get("name", "")) not in names:
            names.append(name)
    dates = {
        (_day(item.delivered_at), item.expires_at, end)
        for item, end in zip(items, ends, strict=True)
    }
    sent = [row.executed_at for row in rows if row.executed_at]
    sent_days = {_day(moment) for moment in sent}
    # A paused clock has no date to promise, so the card promises none for its products;
    # each running clock keeps its own date on its line.
    held = sum(item.status == S.QUEUED and item.sla_paused_at is not None for item in items)
    dues = [due for item in items if (due := order_status.running_deadline(item))]
    # Late items promised at different times share no one date; each line prints its own.
    apart = lead == "late" and len({due.replace(second=0, microsecond=0) for due in dues}) > 1
    hours = [_hours_after_details(item) for item in items]
    today = timezone.localdate()
    warranty = OrderItem.CancelReason.WARRANTY_REFUND
    shares = [
        row
        for item in items
        if item.cancel_reason == warranty
        and (row := refunds[item.pk]) is not None
        and row.amount < item.paid_amount
    ]
    answered = [
        (item, claim_answer(item), moved)
        for item in items
        if (moved := getattr(item, "moved_at", None))
    ]
    recent = timezone.now() - ANSWER_LEADS
    rejected = [(item, at) for item, how, at in answered if how == "rejected" and at > recent]
    replaced = [(item, at) for item, how, at in answered if how == "replaced"]
    replaced_at = max((moved for _, moved in replaced), default=None)
    return {
        "reason": next(iter(by_reason)) if len(by_reason) == 1 else "",
        "reasons": [
            # What stopped early owes the share of the warranty's days left, not the whole price.
            {"reason": key, "names": names, "share": key == warranty and bool(shares)}
            for key, names in by_reason.items()
        ],
        "paid": any(item.paid_at for item in items),
        # The promise covers every item; a delay counts from the first time missed.
        "due_at": (None if held or apart else (min if lead == "late" else max)(dues, default=None)),
        "hours": None if held or None in hours else max(filter(None, hours), default=None),
        "paused": bool(held),
        "partly_paused": 0 < held < len(items),
        "delivered_at": items[0].delivered_at,
        "expires_at": items[0].expires_at,
        "warranty_end": ends[0],
        "in_warranty": any(end is not None and today <= end for end in ends),
        "refund": sum((row.amount for row in rows), Decimal(0)),
        "refunded_at": max(sent) if len(sent_days) == 1 else None,
        "returned": any(getattr(item, "moved_from", None) == S.REFUNDED for item in items),
        "requested_at": max(
            (
                moved
                for item in items
                if item.status == S.REPLACEMENT_REQUESTED
                and (moved := getattr(item, "moved_at", None))
            ),
            default=None,
        ),
        "rejected_at": max((moved for _, moved in rejected), default=None),
        "rejected_names": _names(item for item, _ in rejected),
        "replaced_at": replaced_at,
        # The heading gives one day, so it names what was replaced on that day.
        "replaced_names": _names(
            item for item, moved in replaced if _day(moved) == _day(replaced_at)
        ),
        "uniform": len(dates) == 1 and len(sent_days) <= 1 and not held and not apart,
    }


def claim_answer(item: OrderItem) -> str:
    """How the last replacement request was answered: with a new set, or with a no."""
    if item.status != S.DELIVERED or getattr(item, "moved_from", None) != S.REPLACEMENT_REQUESTED:
        return ""
    return "replaced" if getattr(item, "moved_to_new_set", False) else "rejected"


_STEP = {"unpaid": 1, "awaiting_input": 2, "queued": 2, "late": 2}


def _steps(order: Order, states: set[str], card: dict[str, Any]) -> list[dict[str, Any]]:
    """The way to the delivery, for an order that is on it as one: what is done and when, and
    the step it stands at. A delivered, closed or mixed order has no one place on it."""
    state = next(iter(states)) if len(states) == 1 else ""
    if state not in _STEP:
        return []
    paid = getattr(order, "verified_payments", None)
    done = [order.created_at, paid[0].verified_at if paid else None]
    return [
        {
            "label": label,
            "place": "done" if place < _STEP[state] else "now" if place == _STEP[state] else "next",
            "at": done[place] if place < _STEP[state] else None,
        }
        for place, label in enumerate(("ثبت سفارش", "پرداخت", "آماده‌سازی", "تحویل"))
    ]


def _hours_after_details(item: OrderItem) -> int | None:
    """What the delivery promise will be once the details arrive: a paused clock keeps what
    was left of it, nothing if it was already late, and a first request starts the product's
    full time."""
    if item.sla_paused_at and item.due_at:
        left = (item.due_at - item.sla_paused_at).total_seconds()
        return ceil(left / 3600) if left > 0 else None
    hours = item.product_snapshot.get("delivery_hours")
    return int(hours) if hours else None


def _money(order: Order, refunds: dict[int, Refund | None]) -> dict[str, Any]:
    """Money that moved, read from the ledger rows and never worked out here."""
    payments = getattr(order, "verified_payments", None)
    if payments is None:
        payments = list(order.payments.filter(status=Payment.Status.VERIFIED))
    paid = payments[0] if payments else None
    rows = [refund for refund in refunds.values() if refund is not None]
    return {
        "paid": paid.amount if paid else None,
        "paid_at": paid.verified_at if paid else None,
        "returned": sum(
            (row.amount for row in rows if row.status == Refund.Status.EXECUTED), Decimal(0)
        ),
        "owed": sum((row.amount for row in rows if row.status == Refund.Status.OWED), Decimal(0)),
    }


def _history(**where: Any) -> Iterable[tuple[int, str, str | None, str, datetime, str]]:
    return (
        OrderItemEvent.objects.filter(holiday__isnull=True, **where)
        # A deletion or a repeated request is not news; a moved delivery time is. A holiday's
        # own lines are not either: the page shows its pause and the new time.
        .exclude(Q(from_status=F("to_status")) & ~Q(to_status=S.QUEUED))
        # How a replacement request was answered. Only whether a note exists is read: the note
        # itself is the operator's.
        .annotate(
            answer=Case(When(note="", then=Value("replaced")), default=Value("rejected")),
        )
        .order_by("created_at", "pk")
        .values_list(
            "order_item_id",
            "order_item__product_snapshot__name",
            "from_status",
            "to_status",
            "created_at",
            "answer",
        )
    )


def _words(before: str | None, after: str, answer: str) -> str:
    if before == S.REPLACEMENT_REQUESTED and after == S.DELIVERED:
        return {"replaced": "تعویض انجام شد", "rejected": "درخواست تعویض رد شد"}.get(answer, "")
    return _MOVES.get((before, after)) or _ARRIVALS[after]


def customer_timeline(order: Order) -> list[dict[str, Any]]:
    """What happened to the order, oldest first: one row for what several items did together."""
    rows: dict[tuple[str, datetime], dict[str, Any]] = {}
    for _, name, before, after, at, answer in _history(order_item__order=order):
        words = _words(before, after, answer)
        if not words:
            continue
        row = rows.setdefault(
            (words, at.replace(second=0, microsecond=0)),
            {"names": [], "status": words, "at": at, "tone": _tone(before, after, answer)},
        )
        if name not in row["names"]:
            row["names"].append(name)
    return list(rows.values())


def _tone(before: str | None, after: str, answer: str) -> str:
    if after == S.DELIVERED:
        return "closed" if before == S.REPLACEMENT_REQUESTED and answer == "rejected" else "done"
    if after == S.CANCELLED:
        return "problem"
    return "closed" if after == S.REFUNDED else "progress"


def customer_requests(order: Order) -> dict[int, list[dict[str, Any]]]:
    """Each item's replacement requests, newest first, with how each was answered and when.

    The shop's answer is written for this buyer. Of what the buyer wrote only its existence is
    known here: the words open by a logged reveal alone (ADR-0007). Nor is a private note read,
    only whether there is one.
    """
    moves = (
        OrderItemEvent.objects.filter(order_item__order=order)
        .filter(Q(from_status=S.REPLACEMENT_REQUESTED) | Q(to_status=S.REPLACEMENT_REQUESTED))
        .exclude(from_status=F("to_status"))
        .annotate(
            replaced=Case(When(note="", then=Value(True)), default=Value(False)),
            wrote=Exists(ClaimDetail.objects.filter(event=OuterRef("pk"), text__isnull=False)),
        )
        .order_by("pk")
        .values_list(
            "pk", "order_item_id", "to_status", "created_at", "claim_reason", "replaced", "wrote"
        )
    )
    asked: dict[int, list[dict[str, Any]]] = {}
    for pk, item_id, to, at, reason, replaced, wrote in moves:
        requests = asked.setdefault(item_id, [])
        if to == S.REPLACEMENT_REQUESTED:
            requests.append(
                {
                    "pk": pk,
                    "number": len(requests) + 1,
                    "at": at,
                    "reason": OrderItemEvent.ClaimReason(reason).label if reason else "",
                    "wrote": wrote,
                    "state": "open",
                    "answered_at": None,
                    "answer": "",
                }
            )
        elif requests:
            outcome = "cancelled" if to != S.DELIVERED else "replaced" if replaced else "rejected"
            requests[-1].update(state=outcome, answered_at=at)
    answers = _answers([one["pk"] for requests in asked.values() for one in requests])
    for requests in asked.values():
        for one in requests:
            one["answer"], one["telegram"] = answers.get(one["pk"], ("", ""))
            one["pill"] = order_status.claim_pill(one["state"])
        requests.reverse()
    return asked


def _answers(events: list[int]) -> dict[int, tuple[str, str]]:
    if not events:
        return {}
    rows = ClaimDetail.objects.filter(event_id__in=events)
    try:
        return {
            row.event_id: (row.answer or "", row.telegram)
            for row in rows.only("event_id", "answer", "telegram")
        }
    except ImproperlyConfigured:  # without its key the page opens, and says to ask support
        return {}


def order_for_tracking(token: str) -> list[dict[str, Any]] | None:
    """Item statuses and their history, with no money, refund or clock behind them."""
    found = (
        Order.objects.filter(tracking_token=token).values_list("pk", "unpaid_expires_at").first()
    )
    if found is None:
        return None
    order_id, unpaid_until = found
    # As the order page says it: an unpaid order past its deadline has lapsed, sweep or not.
    lapsed = unpaid_until <= timezone.now()
    rows = list(
        OrderItem.objects.filter(order_id=order_id)
        .order_by("pk")
        .values("pk", "product_snapshot__name", "status", "cancel_reason", "created_at")
    )
    groups: dict[str, dict[str, Any]] = {}
    names = {}
    for row in rows:
        name = row["product_snapshot__name"]
        names[row["pk"]] = name
        group = groups.setdefault(
            name, {"name": name, "states": [], "created_at": row["created_at"], "timeline": []}
        )
        state = order_status.tracking_state(row["status"], row["cancel_reason"] or "")
        group["states"].append("expired" if state == "unpaid" and lapsed else state)
    seen = set()
    for item_id, _, before, after, at, answer in _history(order_item__order_id=order_id):
        name = names[item_id]
        words = _words(before, after, answer)
        key = (name, words, at.replace(second=0, microsecond=0))
        if words and key not in seen:
            seen.add(key)
            groups[name]["timeline"].append(
                {"status": words, "at": at, "tone": _tone(before, after, answer)}
            )
    tracked = []
    for group in groups.values():
        pill = order_status.pill(order_status.lead_state(group["states"]))
        tracked.append(
            {
                "name": group["name"],
                "pill": pill,
                "status": pill["label"],
                "created_at": group["created_at"],
                "timeline": group["timeline"],
            }
        )
    return tracked
