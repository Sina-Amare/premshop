from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

from apps.core.formatting import to_latin_digits, to_persian_digits
from apps.orders.selectors import item_numbers
from apps.payments.models import Payment, Refund, ReturnedTransfer, UnmatchedMoney

TEHRAN = ZoneInfo("Asia/Tehran")
# Of these orders, by id, the ones the person may see.
Viewable = Callable[[Collection[int]], set[int]]


def reference_key(reference: str) -> str:
    digits = reference.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    return "".join(digits.split())


def reference_search(typed: str) -> Q:
    """Stored with Latin digits; one recorded earlier keeps the digits it was typed in."""
    latin = to_latin_digits(typed)
    return (
        Q(bank_ref__icontains=latin)
        | Q(bank_ref__icontains=to_persian_digits(latin))
        | Q(bank_ref__icontains=typed)
    )


def sent_together(refund: Refund, refunds: Iterable[Refund]) -> list[Refund]:
    """Of an order's refunds, those that went out in this one's bank transfer. A short reference
    can come up twice, but one receipt also has one day and one destination."""

    def receipt(row: Refund) -> tuple[Any, ...]:
        key = reference_key(row.bank_ref)
        day = row.executed_at and timezone.localdate(row.executed_at)
        return key, day, row.destination_kind, row.destination_last4

    executed = [row for row in refunds if row.status == Refund.Status.EXECUTED]
    return [row for row in executed if receipt(row) == receipt(refund)]


def reference_index() -> dict[str, dict[int, int]]:
    index: dict[str, dict[int, int]] = defaultdict(dict)
    payments = Payment.objects.filter(status=Payment.Status.VERIFIED).values_list(
        "bank_ref", "order_id", "order__order_number"
    )
    refunds = Refund.objects.filter(status=Refund.Status.EXECUTED).values_list(
        "bank_ref", "order_item__order_id", "order_item__order__order_number"
    )
    returned = ReturnedTransfer.objects.values_list(
        "bank_ref", "refund__order_item__order_id", "refund__order_item__order__order_number"
    )
    # shortcut: scan the small ledger; use an indexed comparison key when its size warrants it.
    for rows in (payments, refunds, returned):
        for reference, order_id, number in rows:
            if key := reference_key(reference):
                index[key][order_id] = number
    return dict(index)


def reference_matches(
    reference: str, order_id: int, *, viewable: Viewable = set
) -> dict[int, int | None]:
    """The other orders this bank reference is on, without the number of one the person may not
    see: that the reference is in use is theirs to know, whose it is not."""
    found = reference_index().get(reference_key(reference), {})
    others = found.keys() - {order_id}
    seen = viewable(others)
    return {pk: number if pk in seen else None for pk, number in found.items() if pk in others}


def orders_of(rows: Iterable[UnmatchedMoney]) -> set[int]:
    """The orders these rows name: the one each came with, and the one it was used for."""
    named = [(row.order_id, row.payment.order_id if row.payment else None) for row in rows]
    return {pk for pair in named for pk in pair if pk is not None}


def listed_with(reference: str) -> list[UnmatchedMoney]:
    """The rows of the list this reference is on. A mistaken row says nothing any more."""
    key = reference_key(reference)
    rows = UnmatchedMoney.objects.exclude(status=UnmatchedMoney.Status.MISTAKE)
    return [row for row in rows if reference_key(row.bank_ref) == key]


def came_in_with(reference: str) -> bool:
    """Whether this is the number of money that reached the account: a payment, or a row above."""
    key = reference_key(reference)
    paid = Payment.objects.filter(status=Payment.Status.VERIFIED).values_list("bank_ref", flat=True)
    return any(reference_key(one) == key for one in paid) or bool(listed_with(reference))


def reconciliation(day: date, *, viewable: Viewable = set) -> dict[str, Any]:
    start = datetime.combine(day, time.min, TEHRAN)
    end = datetime.combine(day + timedelta(days=1), time.min, TEHRAN)
    paid = Payment.objects.filter(
        status=Payment.Status.VERIFIED, verified_at__gte=start, verified_at__lt=end
    ).select_related("order", "matched_by")
    sent = Q(executed_at__gte=start, executed_at__lt=end)
    returned = ReturnedTransfer.objects.filter(sent | Q(returned_on=day))
    back = (
        Refund.objects.filter(
            Q(created_at__gte=start, created_at__lt=end)
            | sent
            | Q(pk__in=returned.values("refund_id"))
        )
        .select_related("order_item__order", "created_by", "executed_by")
        .prefetch_related("returned__executed_by")
        .defer("order_item__customer_input")
    )
    # Every time its money went out, in turn; the refund itself says the last one, if any.
    transfers: list[tuple[Refund, int, Any]] = [
        (row, place, transfer)
        for row in back
        for place, transfer in enumerate([*row.returned.all(), row])
    ]
    # Only the day's orders and those that share a reference with one of them are asked about.
    everywhere = reference_index()
    references = [*(row.bank_ref for row in paid), *(row.bank_ref for _, _, row in transfers)]
    index = {key: everywhere.get(key, {}) for key in map(reference_key, references)}
    seen = viewable(
        {row.order_id for row in paid}
        | {row.order_item.order_id for row in back}
        | {pk for found in index.values() for pk in found}
    )
    index = {
        key: {pk: number for pk, number in found.items() if pk in seen}
        for key, found in index.items()
    }

    def duplicates(reference: str, order_id: int) -> dict[int, int]:
        return {
            pk: number
            for pk, number in index.get(reference_key(reference), {}).items()
            if pk != order_id
        }

    payments: list[dict[str, Any]] = [
        {"payment": row, "duplicates": duplicates(row.bank_ref, row.order_id)}
        for row in paid
        if row.order_id in seen
    ]
    refunds: list[dict[str, Any]] = [
        {
            "refund": row,
            "transfer": transfer,
            # Owed once, however many times it was sent.
            "owed_today": place == 0 and start <= row.created_at < end,
            "sent_today": transfer.executed_at is not None and start <= transfer.executed_at < end,
            "returned_today": getattr(transfer, "returned_on", None) == day,
            "duplicates": duplicates(transfer.bank_ref, row.order_item.order_id),
        }
        for row, place, transfer in transfers
        if row.order_item.order_id in seen
    ]
    refunds = [
        row for row in refunds if row["owed_today"] or row["sent_today"] or row["returned_today"]
    ]
    # Each repeated number once, however many of the day's rows carry it, with all its orders.
    twice = [row["payment"].bank_ref for row in payments if row["duplicates"]]
    twice += [row["transfer"].bank_ref for row in refunds if row["duplicates"]]
    repeated = {
        reference_key(reference): {
            "reference": reference,
            "orders": index[reference_key(reference)],
        }
        for reference in twice
    }

    paid_today = {row["payment"].pk for row in payments}
    # Open money is on every day's page until someone says what became of it.
    listed = (
        UnmatchedMoney.objects.exclude(status=UnmatchedMoney.Status.MISTAKE)
        .filter(
            Q(status=UnmatchedMoney.Status.OPEN)
            | Q(arrived_on=day)
            | Q(returned_on=day)
            | Q(payment__in=paid_today)
        )
        .select_related("order", "payment__order", "created_by", "closed_by")
    )
    unmatched: list[dict[str, Any]] = [
        {
            "money": row,
            "arrived_today": row.arrived_on == day,
            # On its payment's day, which counts the same money there: closing the row later
            # changes neither day.
            "used_today": row.payment_id in paid_today,
            "sent_back_today": row.returned_on == day,
            "open": row.status == UnmatchedMoney.Status.OPEN,
        }
        for row in listed
    ]

    def total(flag: str) -> Decimal:
        return sum((row["refund"].amount for row in refunds if row[flag]), Decimal(0))

    def money(flag: str) -> Decimal:
        return sum((row["money"].amount for row in unmatched if row[flag]), Decimal(0))

    payment_total = sum((row["payment"].amount for row in payments), Decimal(0))
    figures = {
        "payment_total": payment_total,
        "owed_total": total("owed_today"),
        "sent_total": total("sent_today"),
        "returned_total": total("returned_today"),
        "arrived_total": money("arrived_today"),
        "used_total": money("used_today"),
        "sent_back_total": money("sent_back_today"),
        "open_total": money("open"),
    }
    return {
        "payments": payments,
        "refunds": refunds,
        "unmatched": unmatched,
        "money_orders": viewable(orders_of(row["money"] for row in unmatched)),
        "repeated": list(repeated.values()),
        "item_numbers": item_numbers({row["refund"].order_item.order_id for row in refunds}),
        **figures,
        # What the bank's own list adds up to on this day, in and out.
        "bank_in": payment_total
        + figures["arrived_total"]
        - figures["used_total"]
        + figures["returned_total"],
        "bank_out": figures["sent_total"] + figures["sent_back_total"],
    }
