from collections import defaultdict
from collections.abc import Callable, Collection
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import Q

from apps.core.formatting import to_latin_digits, to_persian_digits
from apps.orders.selectors import item_numbers
from apps.payments.models import Payment, Refund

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


def reference_index() -> dict[str, dict[int, int]]:
    index: dict[str, dict[int, int]] = defaultdict(dict)
    payments = Payment.objects.filter(status=Payment.Status.VERIFIED).values_list(
        "bank_ref", "order_id", "order__order_number"
    )
    refunds = Refund.objects.filter(status=Refund.Status.EXECUTED).values_list(
        "bank_ref", "order_item__order_id", "order_item__order__order_number"
    )
    # shortcut: scan the small ledger; use an indexed comparison key when its size warrants it.
    for rows in (payments, refunds):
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


def reconciliation(day: date, *, viewable: Viewable = set) -> dict[str, Any]:
    start = datetime.combine(day, time.min, TEHRAN)
    end = datetime.combine(day + timedelta(days=1), time.min, TEHRAN)
    paid = Payment.objects.filter(
        status=Payment.Status.VERIFIED, verified_at__gte=start, verified_at__lt=end
    ).select_related("order", "matched_by")
    back = (
        Refund.objects.filter(
            Q(created_at__gte=start, created_at__lt=end)
            | Q(executed_at__gte=start, executed_at__lt=end)
        )
        .select_related("order_item__order", "created_by", "executed_by")
        .defer("order_item__customer_input")
    )
    # Only the day's orders and those that share a reference with one of them are asked about.
    everywhere = reference_index()
    references = [*(row.bank_ref for row in paid), *(row.bank_ref for row in back)]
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
            "owed_today": start <= row.created_at < end,
            "sent_today": row.executed_at is not None and start <= row.executed_at < end,
            "duplicates": duplicates(row.bank_ref, row.order_item.order_id),
        }
        for row in back
        if row.order_item.order_id in seen
    ]
    # Each repeated number once, however many of the day's rows carry it, with all its orders.
    twice = [row["payment"].bank_ref for row in payments if row["duplicates"]]
    twice += [row["refund"].bank_ref for row in refunds if row["duplicates"]]
    repeated = {
        reference_key(reference): {
            "reference": reference,
            "orders": index[reference_key(reference)],
        }
        for reference in twice
    }
    return {
        "payments": payments,
        "refunds": refunds,
        "repeated": list(repeated.values()),
        "item_numbers": item_numbers({row["refund"].order_item.order_id for row in refunds}),
        "payment_total": sum((row["payment"].amount for row in payments), Decimal(0)),
        "owed_total": sum(
            (row["refund"].amount for row in refunds if row["owed_today"]), Decimal(0)
        ),
        "sent_total": sum(
            (row["refund"].amount for row in refunds if row["sent_today"]), Decimal(0)
        ),
    }
