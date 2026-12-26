"""Transactional outbox, structured cards, and daily report for the operator Telegram channel.

Never prints customer credentials, activation inputs, claim details, typed operator notes, or
personal contact data (ADR-0008): only order numbers, product titles, amounts, counts,
statuses, timestamps, and panel links.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections import OrderedDict
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from html import escape
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Sum
from django.utils import timezone
from huey.contrib.djhuey import HUEY
from huey.storage import MemoryStorage

from apps.catalog.models import SupplierAlert
from apps.core import telegram
from apps.core import telegram_emoji as emoji
from apps.core.formatting import format_jalali, format_toman, to_persian_digits
from apps.core.models import MailCycleReading, SmsCreditReading
from apps.core.operator_alert import (
    event_card,
    isolate_name,
    operator_telegram_configured,
    panel_button,
)
from apps.core.panel_links import panel_url
from apps.orders import status as order_status
from apps.orders import work as order_work
from apps.orders.clock import TEHRAN
from apps.orders.models import Delivery, OperatorEvent, Order, OrderItem, OrderItemEvent
from apps.payments.models import Payment, Refund, ReturnedTransfer
from apps.payments.selectors import reconciliation

logger = logging.getLogger(__name__)

# Backoff ladder mirrors customer notifications (ADR-0010): 1m, 5m, 15m, 1h, then 6h for 10 days.
_BACKOFF_SECONDS = (60, 300, 900, 3600, 21600)
_KEEP_TRYING = timedelta(days=10)
_UNCERTAIN_WAIT_SECONDS = 3600
_LEASE_SECONDS = 30
_DAILY_REPORT_TIME = time(0, 5)
_EMPTY_ATTEMPT = ""
_enqueue_lock = threading.Lock()


class _ReportOperator:
    """Permission stub so `queue_overview` counts every operator queue including refunds."""

    def has_perm(self, perm: str) -> bool:
        return True


def _toman(amount: Decimal | int) -> str:
    return f"{format_toman(amount, with_unit=False)} تومان"


def _order_ref(order_number: int) -> str:
    return f"#{to_persian_digits(order_number)}"


def _item_label(item: OrderItem) -> str:
    product = str(item.product_snapshot.get("name") or "")
    plan_title = str(item.product_snapshot.get("plan_title") or "")
    if product and plan_title:
        return f"{isolate_name(product)} · {plan_title}"
    return isolate_name(product) or plan_title


def _summarize_items(items: Sequence[OrderItem], *, max_groups: int = 4) -> str:
    """Group identical product/plan units once with their count so multi-unit orders read cleanly."""
    grouped: OrderedDict[tuple[str, str], tuple[str, int]] = OrderedDict()
    for item in items:
        key = (
            str(item.product_snapshot.get("name") or ""),
            str(item.product_snapshot.get("plan_title") or ""),
        )
        if key in grouped:
            label, count = grouped[key]
            grouped[key] = (label, count + 1)
        else:
            grouped[key] = (_item_label(item), 1)
    entries = list(grouped.values())
    parts: list[str] = []
    for label, count in entries[:max_groups]:
        if count > 1:
            parts.append(f"{label} ({to_persian_digits(count)} عدد)")
        else:
            parts.append(label)
    if len(entries) > max_groups:
        parts.append(f"و {to_persian_digits(len(entries) - max_groups)} مورد دیگر")
    return "، ".join(parts)


def _moment(dt: datetime) -> str:
    local = timezone.localtime(dt, TEHRAN)
    return f"{format_jalali(local)}، ساعت {to_persian_digits(local.strftime('%H:%M'))}"


def _order_panel_url(order_id: int) -> str:
    return panel_url("admin:orders_order_change", order_id)


def _profit_or_loss(amount: Decimal, *, profit_label: str, loss_label: str) -> tuple[str, str]:
    if amount < 0:
        return loss_label, _toman(-amount)
    return profit_label, _toman(amount)


def _enqueue_delivery_task() -> None:
    from apps.orders.tasks import deliver_operator_events_now

    try:
        deliver_operator_events_now()
    except Exception as error:  # noqa: BLE001 - durable row stays in PostgreSQL for the minute run
        logger.warning("operator event delivery not queued: %s", type(error).__name__)


def _schedule_delivery() -> None:
    """Trigger immediate delivery without ever blocking web requests on a frozen Redis."""
    if isinstance(HUEY.storage, MemoryStorage):
        _enqueue_delivery_task()
        return
    if not _enqueue_lock.acquire(blocking=False):
        return

    def run() -> None:
        try:
            _enqueue_delivery_task()
        finally:
            _enqueue_lock.release()

    threading.Thread(target=run, name="operator-event-enqueue", daemon=True).start()


def _record(
    *,
    dedupe_key: str,
    kind: str,
    event_at: datetime,
    order: Order | None = None,
    order_item: OrderItem | None = None,
    occurrence_id: int | None = None,
    report_day: date | None = None,
    payload: dict[str, Any] | None = None,
) -> OperatorEvent | None:
    configured = operator_telegram_configured()
    now = timezone.now()
    defaults: dict[str, Any] = {
        "kind": kind,
        "order": order,
        "order_item": order_item,
        "occurrence_id": occurrence_id,
        "event_at": event_at,
        "report_day": report_day,
        "payload": payload or {},
        "status": OperatorEvent.Status.PENDING if configured else OperatorEvent.Status.SKIPPED,
        "next_attempt_at": now if configured else None,
        "last_error": "" if configured else "telegram_not_configured",
        "created_at": now,
    }
    try:
        with transaction.atomic():
            row, created = OperatorEvent.objects.get_or_create(
                dedupe_key=dedupe_key[:120], defaults=defaults
            )
    except IntegrityError:
        return None
    if created and row.status == OperatorEvent.Status.PENDING:
        transaction.on_commit(_schedule_delivery)
    return row if created else None


def record_order_placed(order: Order, *, at: datetime) -> OperatorEvent | None:
    return _record(
        dedupe_key=f"order_placed:{order.pk}",
        kind=OperatorEvent.Kind.ORDER_PLACED,
        order=order,
        occurrence_id=order.pk,
        event_at=at,
        payload={"unpaid_expires_at": order.unpaid_expires_at.isoformat()},
    )


def record_payment_confirmed(order: Order, payment: Payment) -> OperatorEvent | None:
    return _record(
        dedupe_key=f"payment_confirmed:{payment.pk}",
        kind=OperatorEvent.Kind.PAYMENT_CONFIRMED,
        order=order,
        occurrence_id=payment.pk,
        event_at=payment.verified_at or timezone.now(),
        payload={"payment_id": payment.pk, "amount": str(payment.amount)},
    )


def record_payment_undone(order: Order, payment: Payment) -> OperatorEvent | None:
    return _record(
        dedupe_key=f"payment_undone:{payment.pk}",
        kind=OperatorEvent.Kind.PAYMENT_UNDONE,
        order=order,
        occurrence_id=payment.pk,
        event_at=payment.undone_at or timezone.now(),
        payload={"payment_id": payment.pk, "amount": str(payment.amount)},
    )


def record_input_received(item: OrderItem, event: OrderItemEvent) -> OperatorEvent | None:
    return _record(
        dedupe_key=f"customer_input_received:{event.pk}",
        kind=OperatorEvent.Kind.INPUT_RECEIVED,
        order=item.order,
        order_item=item,
        occurrence_id=event.pk,
        event_at=event.created_at,
    )


def record_delivery_completed(
    item: OrderItem,
    event: OrderItemEvent,
    *,
    actual_cost: Decimal | None,
    extra_cost: Decimal | None = None,
    is_replacement: bool = False,
) -> OperatorEvent | None:
    return _record(
        dedupe_key=f"delivery_completed:{event.pk}",
        kind=OperatorEvent.Kind.DELIVERY_COMPLETED,
        order=item.order,
        order_item=item,
        occurrence_id=event.pk,
        event_at=event.created_at,
        payload={
            "is_replacement": is_replacement,
            "actual_cost": str(actual_cost) if actual_cost is not None else None,
            "extra_cost": str(extra_cost) if extra_cost is not None else None,
            "expires_at": item.expires_at.isoformat() if item.expires_at is not None else None,
        },
    )


def record_customer_claim(item: OrderItem, event: OrderItemEvent) -> OperatorEvent | None:
    return _record(
        dedupe_key=f"customer_claim:{event.pk}",
        kind=OperatorEvent.Kind.CUSTOMER_CLAIM,
        order=item.order,
        order_item=item,
        occurrence_id=event.pk,
        event_at=event.created_at,
        payload={"claim_reason": event.claim_reason},
    )


def record_item_cancelled(
    item: OrderItem, event: OrderItemEvent, refund: Refund | None = None
) -> OperatorEvent | None:
    return _record(
        dedupe_key=f"item_cancelled:{event.pk}",
        kind=OperatorEvent.Kind.ITEM_CANCELLED,
        order=item.order,
        order_item=item,
        occurrence_id=event.pk,
        event_at=event.created_at,
        payload={
            "by_system": event.actor == OrderItemEvent.Actor.SYSTEM,
            "cancel_reason": item.cancel_reason or "",
            "refund_amount": str(refund.amount) if refund is not None else None,
        },
    )


def record_unpaid_cancelled(
    order: Order,
    *,
    first_event_id: int,
    reason: str,
    actor: str,
    at: datetime,
) -> OperatorEvent | None:
    return _record(
        dedupe_key=f"unpaid_cancelled:{first_event_id}",
        kind=OperatorEvent.Kind.UNPAID_CANCELLED,
        order=order,
        occurrence_id=first_event_id,
        event_at=at,
        payload={"cancel_reason": reason, "actor": actor},
    )


def record_refunds_executed(
    order: Order,
    refunds: Sequence[Refund],
    *,
    first_event_id: int,
    executed_at: datetime,
    at: datetime | None = None,
) -> OperatorEvent | None:
    total = sum((row.amount for row in refunds), Decimal(0))
    return _record(
        dedupe_key=f"item_refunded:{first_event_id}",
        kind=OperatorEvent.Kind.ITEM_REFUNDED,
        order=order,
        occurrence_id=first_event_id,
        event_at=at or timezone.now(),
        payload={
            "refund_count": len(refunds),
            "refund_total": str(total),
            "item_ids": [row.order_item_id for row in refunds],
            "executed_at": executed_at.isoformat(),
        },
    )


def record_refunds_returned(
    order: Order,
    refunds: Sequence[Refund],
    *,
    first_event_id: int,
    returned_on: date,
    at: datetime,
) -> OperatorEvent | None:
    total = sum((row.amount for row in refunds), Decimal(0))
    return _record(
        dedupe_key=f"refund_returned:{first_event_id}",
        kind=OperatorEvent.Kind.REFUND_RETURNED,
        order=order,
        occurrence_id=first_event_id,
        event_at=at,
        payload={
            "refund_count": len(refunds),
            "refund_total": str(total),
            "item_ids": [row.order_item_id for row in refunds],
            "returned_on": returned_on.isoformat(),
        },
    )


def ensure_daily_report(
    day: date | None = None, *, now: datetime | None = None
) -> OperatorEvent | None:
    """Record one durable daily-report row for a completed Tehran day if not already recorded."""
    ref = now or timezone.now()
    if day is None:
        local = timezone.localtime(ref, TEHRAN)
        if local.time() < _DAILY_REPORT_TIME:
            return None
        report_day = local.date() - timedelta(days=1)
    else:
        report_day = day
    return _record(
        dedupe_key=f"daily_report:{report_day.isoformat()}",
        kind=OperatorEvent.Kind.DAILY_REPORT,
        report_day=report_day,
        event_at=ref,
    )


def build_event_card(
    row: OperatorEvent, *, now: datetime | None = None
) -> tuple[str, bool, list[list[dict[str, Any]]] | None] | None:
    """Build `(html, silent, buttons)` for a queued OperatorEvent, or None if superseded."""
    ref = now or timezone.now()
    if row.kind == OperatorEvent.Kind.DAILY_REPORT:
        day = row.report_day or (
            timezone.localtime(row.event_at, TEHRAN).date() - timedelta(days=1)
        )
        message, buttons = build_daily_report(day=day, now=ref)
        return message, True, buttons

    order = Order.objects.filter(pk=row.order_id).first() if row.order_id else None
    if order is None:
        return None
    url = _order_panel_url(order.pk)

    if row.kind == OperatorEvent.Kind.ORDER_PLACED:
        return _build_order_placed(row, order, url)
    if row.kind == OperatorEvent.Kind.PAYMENT_CONFIRMED:
        return _build_payment_confirmed(row, order, url)
    if row.kind == OperatorEvent.Kind.PAYMENT_UNDONE:
        return _build_payment_undone(row, order, url)
    if row.kind == OperatorEvent.Kind.UNPAID_CANCELLED:
        return _build_unpaid_cancelled(row, order, url)
    if row.kind == OperatorEvent.Kind.ITEM_REFUNDED:
        return _build_item_refunded(row, order, url)
    if row.kind == OperatorEvent.Kind.REFUND_RETURNED:
        return _build_refund_returned(row, order, url)

    if row.order_item_id is None:
        return None
    item = (
        OrderItem.objects.filter(pk=row.order_item_id, order_id=order.pk)
        .defer("customer_input")
        .first()
    )
    if item is None:
        return None
    event = (
        OrderItemEvent.objects.filter(pk=row.occurrence_id, order_item_id=item.pk).first()
        if row.occurrence_id
        else None
    )

    if row.kind == OperatorEvent.Kind.INPUT_RECEIVED:
        return _build_input_received(row, order, item, url)
    if row.kind == OperatorEvent.Kind.DELIVERY_COMPLETED:
        return _build_delivery_completed(row, order, item, event, url)
    if row.kind == OperatorEvent.Kind.CUSTOMER_CLAIM:
        return _build_customer_claim(row, order, item, event, url)
    if row.kind == OperatorEvent.Kind.ITEM_CANCELLED:
        return _build_item_cancelled(row, order, item, event, url)
    return None


def _build_order_placed(
    row: OperatorEvent, order: Order, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None] | None:
    items = list(order.items.defer("customer_input").order_by("pk"))
    if not items or not all(it.status == OrderItem.Status.PENDING_PAYMENT for it in items):
        return None
    raw_deadline = row.payload.get("unpaid_expires_at")
    deadline = datetime.fromisoformat(raw_deadline) if raw_deadline else order.unpaid_expires_at
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصولات", _summarize_items(items)),
        ("مبلغ کل", _toman(order.total_amount)),
        ("مهلت پرداخت", _moment(deadline)),
        ("زمان ثبت", _moment(row.event_at)),
    ]
    msg = event_card(emoji.ORDER, "سفارش جدید ثبت شد", rows)
    return msg, True, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="primary")


def _build_payment_confirmed(
    row: OperatorEvent, order: Order, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None] | None:
    payment_id = row.payload.get("payment_id") or row.occurrence_id
    payment = (
        Payment.objects.filter(pk=int(payment_id), order_id=order.pk).first()
        if payment_id is not None
        else None
    )
    if payment is not None and payment.status == Payment.Status.UNDONE:
        return None
    raw_amount = row.payload.get("amount")
    amount = (
        Decimal(raw_amount)
        if raw_amount is not None
        else (payment.amount if payment is not None else order.total_amount)
    )
    items = list(order.items.defer("customer_input").order_by("pk"))
    queued = sum(1 for it in items if it.status == OrderItem.Status.QUEUED)
    awaiting = sum(1 for it in items if it.status == OrderItem.Status.AWAITING_INPUT)
    moved_on = queued == 0 and awaiting == 0
    if moved_on:
        queue_note = "وضعیت این سفارش پس از پرداخت تغییر کرده است"
    elif queued and awaiting:
        queue_note = (
            f"{to_persian_digits(queued)} مورد آماده‌ی تحویل، "
            f"{to_persian_digits(awaiting)} مورد در انتظار اطلاعات مشتری"
        )
    elif awaiting:
        queue_note = f"{to_persian_digits(awaiting)} مورد در انتظار اطلاعات مشتری"
    else:
        queue_note = f"{to_persian_digits(queued)} مورد آماده‌ی تحویل"
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("مبلغ پرداختی", _toman(amount)),
        ("محصولات", _summarize_items(items)),
        ("وضعیت صف", queue_note),
        ("زمان پرداخت", _moment(row.event_at)),
    ]
    msg = event_card(emoji.AMOUNT, "سفارش جدید پرداخت شد", rows)
    return msg, moved_on, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="primary")


def _build_payment_undone(
    row: OperatorEvent, order: Order, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    payment_id = row.payload.get("payment_id") or row.occurrence_id
    payment = (
        Payment.objects.filter(pk=int(payment_id), order_id=order.pk).first()
        if payment_id is not None
        else None
    ) or Payment.objects.filter(order_id=order.pk, status=Payment.Status.UNDONE).order_by(
        "-undone_at", "-pk"
    ).first()
    raw_amount = row.payload.get("amount")
    amount = (
        Decimal(raw_amount)
        if raw_amount is not None
        else (payment.amount if payment is not None else order.total_amount)
    )
    repaid = Payment.objects.filter(
        order_id=order.pk,
        status=Payment.Status.VERIFIED,
        verified_at__gt=row.event_at,
    ).exists()
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("مبلغ", _toman(amount)),
        ("زمان", _moment(row.event_at)),
    ]
    if repaid:
        rows.append(("وضعیت فعلی", "پرداخت جدیدی برای این سفارش ثبت شده است"))
    msg = event_card(emoji.UNDO, "ثبت پرداخت لغو شد", rows)
    return msg, repaid, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="danger")


def _build_input_received(
    row: OperatorEvent, order: Order, item: OrderItem, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None] | None:
    if item.status != OrderItem.Status.QUEUED:
        return None
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصول", _item_label(item)),
        ("وضعیت", "اطلاعات فعال‌سازی ثبت شد و محصول آماده‌ی تحویل است"),
    ]
    due = order_status.running_deadline(item)
    if due is not None:
        rows.append(("مهلت تحویل", _moment(due)))
    elif item.sla_paused_at is not None:
        rows.append(("مهلت تحویل", "متوقف در تعطیلی"))
    rows.append(("زمان ثبت", _moment(row.event_at)))
    msg = event_card(emoji.INPUT, "اطلاعات مشتری ثبت شد", rows)
    return msg, False, panel_button(f"{emoji.ORDER} تحویل در پنل", url, style="primary")


def _build_delivery_completed(
    row: OperatorEvent,
    order: Order,
    item: OrderItem,
    event: OrderItemEvent | None,
    url: str,
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    payload = row.payload or {}
    if "is_replacement" in payload:
        is_replacement = bool(payload["is_replacement"])
    else:
        is_replacement = (
            event is not None and event.from_status == OrderItem.Status.REPLACEMENT_REQUESTED
        )
    title = "تعویض ثبت شد" if is_replacement else "تحویل ثبت شد"
    icon = emoji.RENEW if is_replacement else emoji.DELIVERED
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصول", _item_label(item)),
    ]
    raw_actual = payload.get("actual_cost")
    raw_extra = payload.get("extra_cost")
    actual_cost = Decimal(raw_actual) if raw_actual is not None else item.actual_cost
    extra_cost = Decimal(raw_extra) if raw_extra is not None else None
    if is_replacement and extra_cost is not None:
        rows.append(("هزینه‌ی تعویض", _toman(extra_cost)))
    if actual_cost is not None:
        net_paid = item.price_snapshot - item.discount_share
        profit = net_paid - actual_cost
        rows.append(
            ("جمع قیمت تأمین" if is_replacement else "قیمت تأمین واقعی", _toman(actual_cost))
        )
        rows.append(
            _profit_or_loss(
                profit,
                profit_label="سود کل این مورد" if is_replacement else "سود این مورد",
                loss_label="ضرر کل این مورد" if is_replacement else "ضرر این مورد",
            )
        )
    raw_expires = payload.get("expires_at")
    expires = date.fromisoformat(raw_expires) if raw_expires else item.expires_at
    if expires is not None:
        rows.append(("پایان اشتراک", format_jalali(expires)))
    rows.append(("زمان", _moment(row.event_at)))
    msg = event_card(icon, title, rows)
    return msg, True, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="primary")


def _build_customer_claim(
    row: OperatorEvent,
    order: Order,
    item: OrderItem,
    event: OrderItemEvent | None,
    url: str,
) -> tuple[str, bool, list[list[dict[str, Any]]] | None] | None:
    if item.status != OrderItem.Status.REPLACEMENT_REQUESTED:
        return None
    raw_reason = row.payload.get("claim_reason") or (event.claim_reason if event else "")
    reason = ""
    if raw_reason in OrderItemEvent.ClaimReason.values:
        reason = str(OrderItemEvent.ClaimReason(raw_reason).label)
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصول", _item_label(item)),
    ]
    if reason:
        rows.append(("دلیل", reason))
    rows.append(("زمان", _moment(row.event_at)))
    msg = event_card(
        emoji.CLAIM,
        "درخواست تعویض جدید",
        rows,
        footer="جزئیات درخواست را در پنل ببینید.",
    )
    return msg, False, panel_button(f"{emoji.ORDER} بررسی درخواست", url, style="danger")


def _build_item_cancelled(
    row: OperatorEvent,
    order: Order,
    item: OrderItem,
    event: OrderItemEvent | None,
    url: str,
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    payload = row.payload or {}
    by_system = (
        bool(payload["by_system"])
        if "by_system" in payload
        else (event is not None and event.actor == OrderItemEvent.Actor.SYSTEM)
    )
    reason_code = payload.get("cancel_reason") or item.cancel_reason or ""
    reason_label = (
        str(OrderItem.CancelReason(reason_code).label)
        if reason_code in OrderItem.CancelReason.values
        else ""
    )
    raw_refund = payload.get("refund_amount")
    if "refund_amount" in payload:
        refund_amount = Decimal(raw_refund) if raw_refund is not None else None
    else:
        refund = Refund.objects.filter(order_item=item).order_by("-pk").first()
        refund_amount = refund.amount if refund is not None else None
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصول", _item_label(item)),
    ]
    if reason_label:
        rows.append(("علت", reason_label))
    if refund_amount is not None:
        rows.append(("بازپرداخت در انتظار واریز", _toman(refund_amount)))
    else:
        rows.append(("بازپرداخت", "ندارد"))
    rows.append(("زمان", _moment(row.event_at)))
    title = "لغو خودکار به‌علت نرسیدن اطلاعات" if by_system else "محصول لغو شد"
    msg = event_card(emoji.CANCEL, title, rows)
    return msg, not by_system, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="primary")


def _build_unpaid_cancelled(
    row: OperatorEvent, order: Order, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    payload = row.payload or {}
    reason_code = payload.get("cancel_reason") or ""
    actor = payload.get("actor") or ""
    if reason_code == OrderItem.CancelReason.EXPIRED_UNPAID or actor == OrderItemEvent.Actor.SYSTEM:
        title = "مهلت پرداخت سفارش تمام شد"
        who = "پایان مهلت پرداخت"
    elif reason_code == OrderItem.CancelReason.OPERATOR or actor == OrderItemEvent.Actor.OPERATOR:
        title = "سفارش پرداخت‌نشده لغو شد"
        who = "پشتیبانی پیش از پرداخت لغو کرد"
    else:
        title = "سفارش پرداخت‌نشده لغو شد"
        who = "مشتری پیش از پرداخت لغو کرد"
    items = list(order.items.defer("customer_input").order_by("pk"))
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصولات", _summarize_items(items)),
        ("مبلغ کل", _toman(order.total_amount)),
        ("علت", who),
        ("زمان", _moment(row.event_at)),
    ]
    msg = event_card(emoji.CANCEL, title, rows)
    return msg, True, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="primary")


def _build_item_refunded(
    row: OperatorEvent, order: Order, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    payload = row.payload or {}
    item_ids = payload.get("item_ids") or ([row.order_item_id] if row.order_item_id else [])
    items = list(
        OrderItem.objects.filter(order_id=order.pk, pk__in=item_ids)
        .defer("customer_input")
        .order_by("pk")
    )
    count = int(payload.get("refund_count") or len(items) or 1)
    raw_total = payload.get("refund_total")
    if raw_total is not None:
        total = Decimal(raw_total)
    else:
        total = Refund.objects.filter(
            order_item_id__in=item_ids, status=Refund.Status.EXECUTED
        ).aggregate(total=Sum("amount"))["total"] or Decimal(0)
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصولات", _summarize_items(items)),
    ]
    if count > 1:
        rows.append(("تعداد موارد", f"{to_persian_digits(count)} مورد"))
    rows.append(("مبلغ واریزشده", _toman(total)))
    rows.append(("زمان", _moment(row.event_at)))
    msg = event_card(emoji.REFUND, "بازپرداخت واریز شد", rows)
    return msg, True, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="primary")


def _build_refund_returned(
    row: OperatorEvent, order: Order, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None] | None:
    payload = row.payload or {}
    item_ids = payload.get("item_ids") or ([row.order_item_id] if row.order_item_id else [])
    if (
        item_ids
        and not Refund.objects.filter(
            order_item_id__in=item_ids, status=Refund.Status.OWED
        ).exists()
    ):
        return None
    items = list(
        OrderItem.objects.filter(order_id=order.pk, pk__in=item_ids)
        .defer("customer_input")
        .order_by("pk")
    )
    count = int(payload.get("refund_count") or len(items) or 1)
    raw_total = payload.get("refund_total")
    if raw_total is not None:
        total = Decimal(raw_total)
    else:
        total = Refund.objects.filter(
            order_item_id__in=item_ids, status=Refund.Status.OWED
        ).aggregate(total=Sum("amount"))["total"] or Decimal(0)
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصولات", _summarize_items(items)),
    ]
    if count > 1:
        rows.append(("تعداد موارد", f"{to_persian_digits(count)} مورد"))
    rows.append(("مبلغ بدهی مجدد", _toman(total)))
    rows.append(("زمان", _moment(row.event_at)))
    msg = event_card(
        emoji.LIMITED,
        "واریز بازپرداخت برگشت خورد",
        rows,
        footer="این مبلغ دوباره در صف بازپرداخت قرار گرفت.",
    )
    return msg, False, panel_button(f"{emoji.ORDER} بررسی بازپرداخت", url, style="danger")


def recover_expired_leases(*, now: datetime | None = None) -> int:
    """Return rows whose worker died mid-send back to PENDING so the next sweep delivers them."""
    ref = now or timezone.now()
    with transaction.atomic():
        expired = list(
            OperatorEvent.objects.select_for_update(skip_locked=True).filter(
                status=OperatorEvent.Status.SENDING,
                lease_until__lte=ref,
            )
        )
        for row in expired:
            row.status = OperatorEvent.Status.PENDING
            row.attempt_token = _EMPTY_ATTEMPT
            row.lease_until = None
            row.next_attempt_at = ref
            row.save(update_fields=["status", "attempt_token", "lease_until", "next_attempt_at"])
    return len(expired)


def deliver_pending_events(
    *,
    now: datetime | None = None,
    after_claim_hook: Any = None,
) -> int:
    """Deliver due OperatorEvent rows to Telegram, stopping at the first network or 429 failure."""
    ref = now or timezone.now()
    recover_expired_leases(now=ref)
    if not operator_telegram_configured():
        return 0
    raw_chat = settings.OPERATOR_TELEGRAM_CHAT_ID
    if raw_chat is None:
        return 0
    chat_id = int(raw_chat)
    delivered = 0

    while True:
        with transaction.atomic():
            row = (
                OperatorEvent.objects.select_for_update(skip_locked=True)
                .filter(status=OperatorEvent.Status.PENDING, next_attempt_at__lte=ref)
                .order_by("created_at", "pk")
                .first()
            )
            if row is None:
                return delivered
            built = build_event_card(row, now=ref)
            if built is None:
                row.status = OperatorEvent.Status.SKIPPED
                row.next_attempt_at = None
                row.last_error = "superseded"
                row.save(update_fields=["status", "next_attempt_at", "last_error"])
                continue
            token = uuid.uuid4().hex
            row.status = OperatorEvent.Status.SENDING
            row.attempts += 1
            row.attempt_token = token
            row.last_attempt_at = ref
            row.lease_until = ref + timedelta(seconds=_LEASE_SECONDS)
            row.save(
                update_fields=[
                    "status",
                    "attempts",
                    "attempt_token",
                    "last_attempt_at",
                    "lease_until",
                ]
            )
            event_id = row.pk
            was_uncertain = row.delivery_uncertain
            message, silent, buttons = built

        if after_claim_hook is not None:
            after_claim_hook(event_id, token)

        send_error: telegram.TelegramError | None = None
        try:
            telegram.send_message(
                chat_id,
                message,
                buttons=buttons,
                disable_notification=silent,
            )
        except telegram.TelegramError as exc:
            send_error = exc
        except Exception as exc:  # noqa: BLE001 - treat unexpected transport errors as retryable
            logger.error("operator event %s send error: %s", event_id, type(exc).__name__)
            send_error = telegram.TelegramError(None, uncertain=False)

        done_at = now or timezone.now()
        stop_run = False
        with transaction.atomic():
            locked = OperatorEvent.objects.select_for_update().filter(pk=event_id).first()
            if (
                locked is None
                or locked.status != OperatorEvent.Status.SENDING
                or locked.attempt_token != token
            ):
                continue

            locked.attempt_token = _EMPTY_ATTEMPT
            locked.lease_until = None
            if send_error is None:
                locked.status = OperatorEvent.Status.SENT
                locked.sent_at = done_at
                locked.next_attempt_at = None
                locked.last_error = ""
                delivered += 1
            else:
                permanent = not send_error.uncertain and send_error.status in (400, 403, 404)
                uncertain_twice = was_uncertain and send_error.uncertain
                too_old = done_at - locked.created_at >= _KEEP_TRYING
                if send_error.uncertain:
                    locked.delivery_uncertain = True
                    locked.last_error = (
                        "uncertain_twice"
                        if uncertain_twice
                        else f"uncertain_{send_error.status or 'network'}"
                    )
                else:
                    locked.last_error = f"telegram_{send_error.status or 'network'}"

                if permanent or uncertain_twice or too_old:
                    locked.status = OperatorEvent.Status.FAILED
                    locked.next_attempt_at = None
                else:
                    if send_error.uncertain:
                        wait_seconds = _UNCERTAIN_WAIT_SECONDS
                    else:
                        idx = min(max(0, locked.attempts - 1), len(_BACKOFF_SECONDS) - 1)
                        wait_seconds = max(_BACKOFF_SECONDS[idx], send_error.retry_after or 0)
                    locked.status = OperatorEvent.Status.PENDING
                    locked.next_attempt_at = done_at + timedelta(seconds=wait_seconds)
                # Stop on the first transient / rate-limit failure so waiting cards do not tie
                # up worker threads during a Telegram outage.
                if not permanent:
                    stop_run = True

            locked.save(
                update_fields=[
                    "status",
                    "attempt_token",
                    "lease_until",
                    "sent_at",
                    "next_attempt_at",
                    "delivery_uncertain",
                    "last_error",
                ]
            )

        if stop_run:
            return delivered


def _tehran_day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=TEHRAN)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=TEHRAN)
    return start, end


def _backdated_refunds_entered_on(start: datetime, end: datetime) -> tuple[int, Decimal]:
    """Refunds recorded in the panel on `report_day` whose bank transfer date was earlier."""
    events = list(
        OrderItemEvent.objects.filter(
            created_at__gte=start,
            created_at__lt=end,
            from_status=OrderItem.Status.CANCELLED,
            to_status=OrderItem.Status.REFUNDED,
        )
        .select_related("order_item__refund")
        .order_by("pk")
    )
    if not events:
        return 0, Decimal(0)
    count = 0
    total = Decimal(0)
    for ev in events:
        refund = getattr(ev.order_item, "refund", None)
        if refund is None:
            continue
        executed_at = refund.executed_at
        if executed_at is None:
            # Transfer was later returned; look at the ReturnedTransfer recorded after this event.
            rt = (
                ReturnedTransfer.objects.filter(refund=refund, created_at__gte=ev.created_at)
                .order_by("created_at", "pk")
                .first()
            )
            executed_at = rt.executed_at if rt is not None else None
        if executed_at is not None and executed_at < start:
            count += 1
            total += refund.amount
    return count, total


def _delivery_profit_and_replacement_cost(
    start: datetime, end: datetime
) -> tuple[int, int, Decimal, Decimal]:
    """Return `(delivered_count, costed_count, net_profit, replacement_cost)` for a Tehran day.

    Excludes items cancelled or refunded (or holding a refund), uses frozen first-delivery cost
    when available, and subtracts the extra cost of replacements recorded on that day.
    """
    delivered_qs = OrderItem.objects.filter(delivered_at__gte=start, delivered_at__lt=end).defer(
        "customer_input"
    )
    delivered_count = delivered_qs.count()

    has_refund = Exists(Refund.objects.filter(order_item_id=OuterRef("pk")))
    standing_items = list(
        delivered_qs.exclude(
            status__in=[OrderItem.Status.CANCELLED, OrderItem.Status.REFUNDED]
        ).exclude(has_refund)
    )
    standing_ids = [it.pk for it in standing_items]
    first_costs: dict[int, Decimal] = {}
    if standing_ids:
        for ev in OperatorEvent.objects.filter(
            kind=OperatorEvent.Kind.DELIVERY_COMPLETED,
            order_item_id__in=standing_ids,
        ).order_by("event_at", "pk"):
            item_pk = ev.order_item_id
            if item_pk is None or item_pk in first_costs or ev.payload.get("is_replacement"):
                continue
            raw_cost = ev.payload.get("actual_cost")
            if raw_cost is not None:
                first_costs[item_pk] = Decimal(raw_cost)

    costed_count = 0
    profit = Decimal(0)
    for item in standing_items:
        cost = first_costs.get(item.pk, item.actual_cost)
        if cost is None:
            continue
        costed_count += 1
        profit += (item.price_snapshot - item.discount_share) - cost

    replacement_cost = Decimal(0)
    for ev in OperatorEvent.objects.filter(
        kind=OperatorEvent.Kind.DELIVERY_COMPLETED,
        event_at__gte=start,
        event_at__lt=end,
    ):
        if ev.payload.get("is_replacement") and ev.payload.get("extra_cost") is not None:
            replacement_cost += Decimal(ev.payload["extra_cost"])

    return delivered_count, costed_count, profit - replacement_cost, replacement_cost


def build_daily_report(
    *, day: date | None = None, now: datetime | None = None
) -> tuple[str, list[list[dict[str, Any]]] | None]:
    """Assemble the daily operational ledger for a Tehran day using the panel's own selectors."""
    from apps.orders.admin import queue_overview
    from apps.orders.services import renewed_items

    ref = now or timezone.now()
    report_day = day or (timezone.localtime(ref, TEHRAN).date() - timedelta(days=1))
    start, end = _tehran_day_bounds(report_day)

    # 1. Money & transfers via the panel's daily bank reconciliation selector.
    recon = reconciliation(report_day, viewable=lambda ids: set(ids))
    paid_orders_count = len(recon["payments"])
    revenue_today: Decimal = recon["payment_total"]
    paid_order_ids = [row["payment"].order_id for row in recon["payments"]]
    discount_today: Decimal = (
        Order.objects.filter(pk__in=paid_order_ids).aggregate(total=Sum("discount_amount"))["total"]
        or Decimal(0)
        if paid_order_ids
        else Decimal(0)
    )
    sent_rows = [row for row in recon["refunds"] if row["sent_today"]]
    refunds_sent_count = len(sent_rows)
    refunds_sent_amount: Decimal = recon["sent_total"]
    returned_rows = [row for row in recon["refunds"] if row["returned_today"]]
    refunds_returned_count = len(returned_rows)
    refunds_returned_amount: Decimal = recon["returned_total"]

    backdated_count, backdated_amount = _backdated_refunds_entered_on(start, end)

    undone_today = Payment.objects.filter(
        status=Payment.Status.UNDONE, undone_at__gte=start, undone_at__lt=end
    )
    undone_count = undone_today.count()
    undone_amount: Decimal = undone_today.aggregate(total=Sum("amount"))["total"] or Decimal(0)

    # 2. Deliveries, real replacements (with a Delivery row), claims (buyer + staff), cancellations.
    delivered_count, costed_count, net_profit, replacement_cost = (
        _delivery_profit_and_replacement_cost(start, end)
    )
    replaced_count = Delivery.objects.filter(
        event__created_at__gte=start,
        event__created_at__lt=end,
        event__from_status=OrderItem.Status.REPLACEMENT_REQUESTED,
    ).count()
    claims_today = OrderItemEvent.objects.filter(
        created_at__gte=start,
        created_at__lt=end,
        to_status=OrderItem.Status.REPLACEMENT_REQUESTED,
    ).count()
    cancelled_today = (
        OrderItemEvent.objects.filter(
            created_at__gte=start,
            created_at__lt=end,
            to_status=OrderItem.Status.CANCELLED,
        )
        .exclude(from_status__in=[OrderItem.Status.PENDING_PAYMENT, OrderItem.Status.REFUNDED])
        .count()
    )

    # 3. Live open queues via the panel's own queue_overview & work helpers (counted by order).
    tiles = queue_overview(_ReportOperator())
    jobs = order_work.order_jobs(tiles)
    unmatched = order_work.unmatched_job()
    if unmatched is not None:
        jobs.append(unmatched)

    expiring_7d = (
        OrderItem.objects.filter(
            status=OrderItem.Status.DELIVERED,
            plan__product__renewable=True,
            expires_at__gte=report_day,
            expires_at__lte=report_day + timedelta(days=7),
        )
        .exclude(pk__in=renewed_items().values("pk"))
        .count()
    )

    # 4. System health: unread supplier alerts & messaging readings.
    unread_alerts = SupplierAlert.objects.filter(acknowledged_at__isnull=True)
    unread_total = unread_alerts.count()
    unread_urgent = unread_alerts.filter(severity=SupplierAlert.Severity.URGENT).count()
    latest_mail = MailCycleReading.objects.order_by("-started_at").first()
    latest_sms = SmsCreditReading.objects.order_by("-started_at").first()

    # Format clean sections
    title = f"گزارش روزانه‌ی پرم‌شاپ · {format_jalali(report_day)}"
    parts = [f"<b>{emoji.REPORT} {escape(title)}</b>"]

    # Section 1: Day's activity
    sales_lines: list[str] = []
    if paid_orders_count:
        line = f"سفارش پرداخت‌شده: {to_persian_digits(paid_orders_count)} · {_toman(revenue_today)}"
        if discount_today:
            line += f" (تخفیف: {_toman(discount_today)})"
        sales_lines.append(line)
    else:
        sales_lines.append("سفارش پرداخت‌شده: ۰")

    if undone_count:
        sales_lines.append(
            f"پرداخت لغوشده: {to_persian_digits(undone_count)} · {_toman(undone_amount)}"
        )

    if delivered_count or replaced_count:
        deliv = f"تحویل‌شده: {to_persian_digits(delivered_count)} مورد"
        if replaced_count:
            deliv += f" · تعویض: {to_persian_digits(replaced_count)} مورد"
        sales_lines.append(deliv)
    else:
        sales_lines.append("تحویل‌شده: ۰")

    if replacement_cost > 0:
        sales_lines.append(f"هزینه‌ی تعویض‌های امروز: {_toman(replacement_cost)}")
    if costed_count or replacement_cost > 0:
        pl_label, pl_value = _profit_or_loss(
            net_profit,
            profit_label="سود برآوردی امروز",
            loss_label="ضرر برآوردی امروز",
        )
        sales_lines.append(f"{pl_label}: {pl_value}")

    if claims_today:
        sales_lines.append(f"درخواست تعویض ثبت‌شده: {to_persian_digits(claims_today)} مورد")
    if cancelled_today:
        sales_lines.append(f"لغو پس از پرداخت: {to_persian_digits(cancelled_today)} مورد")
    if refunds_sent_count:
        sales_lines.append(
            f"بازپرداخت واریزشده: {to_persian_digits(refunds_sent_count)} مورد · "
            f"{_toman(refunds_sent_amount)}"
        )
    if backdated_count:
        sales_lines.append(
            f"بازپرداخت ثبت‌شده برای روزهای قبل: {to_persian_digits(backdated_count)} مورد · "
            f"{_toman(backdated_amount)}"
        )
    if refunds_returned_count:
        sales_lines.append(
            f"بازپرداخت برگشت‌خورده: {to_persian_digits(refunds_returned_count)} مورد · "
            f"{_toman(refunds_returned_amount)}"
        )
    parts.append(
        f"<b>{emoji.AMOUNT} عملکرد روز</b>\n<blockquote>"
        + "\n".join(escape(x) for x in sales_lines)
        + "</blockquote>"
    )

    # Section 2: Live open queues (orders, matching the panel's home page)
    queue_lines: list[str] = []
    for job in jobs:
        if job.count is None:
            continue
        q_line = f"{to_persian_digits(job.count)} {job.text}"
        if job.alarm:
            q_line += f" ({job.alarm})"
        elif job.key == "unmatched" and job.note:
            q_line += f" ({job.note})"
        queue_lines.append(q_line)
    if expiring_7d:
        queue_lines.append(
            f"اشتراک‌های رو به پایان در ۷ روز آینده: {to_persian_digits(expiring_7d)} مورد"
        )
    if not queue_lines:
        queue_lines.append("همه‌ی صف‌ها خالی است.")
    parts.append(
        f"<b>{emoji.COPY} وضعیت صف</b>\n<blockquote>"
        + "\n".join(escape(x) for x in queue_lines)
        + "</blockquote>"
    )

    # Section 3: Health
    health_lines: list[str] = []
    if unread_total:
        h = f"هشدار تأمین‌کننده بررسی‌نشده: {to_persian_digits(unread_total)}"
        if unread_urgent:
            h += f" ({to_persian_digits(unread_urgent)} فوری)"
        health_lines.append(h)
    if latest_sms is not None:
        if latest_sms.outcome == SmsCreditReading.Outcome.FAILED:
            health_lines.append("اعتبار پیامک: نتوانستیم بخوانیم")
        elif latest_sms.credit is not None:
            health_lines.append(f"اعتبار پیامک: {to_persian_digits(f'{int(latest_sms.credit):,}')}")
    if latest_mail is not None:
        if latest_mail.outcome == MailCycleReading.Outcome.FAILED:
            health_lines.append("سهمیه‌ی ایمیل: نتوانستیم بخوانیم")
        elif latest_mail.allowance is not None and latest_mail.used is not None:
            remaining = max(0, latest_mail.allowance - latest_mail.used)
            health_lines.append(
                f"سهمیه‌ی باقی‌مانده‌ی ایمیل: {to_persian_digits(remaining)} از "
                f"{to_persian_digits(latest_mail.allowance)}"
            )
    if health_lines:
        parts.append(
            f"<b>{emoji.SHIELD} سلامت سرویس</b>\n<blockquote>"
            + "\n".join(escape(x) for x in health_lines)
            + "</blockquote>"
        )

    url = panel_url("admin:index")
    buttons = panel_button(f"{emoji.HOME} باز کردن پنل مدیریت", url, style="primary")
    return "\n\n".join(parts), buttons


def send_daily_report(*, day: date | None = None, now: datetime | None = None) -> int:
    """Queue (if missing) and deliver the daily report through the durable OperatorEvent outbox."""
    ref = now or timezone.now()
    ensure_daily_report(day=day, now=ref)
    return deliver_pending_events(now=ref)
