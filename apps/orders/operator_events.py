"""Structured operational events and daily summary for the private Telegram events channel.

Never prints customer credentials, activation inputs, claim details, or personal contact data
(ADR-0008): only order numbers, product titles, amounts, counts, statuses, and panel links.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from html import escape
from typing import Any

from django.core.cache import cache
from django.db.models import F, Sum
from django.utils import timezone

from apps.catalog.models import SupplierAlert
from apps.core import telegram_emoji as emoji
from apps.core.formatting import format_jalali, format_toman, to_persian_digits
from apps.core.models import MailCycleReading, SmsCreditReading
from apps.core.operator_alert import (
    event_card,
    isolate_ltr,
    operator_telegram_configured,
    panel_button,
    send_operator_event,
)
from apps.core.panel_links import panel_url
from apps.orders.clock import TEHRAN
from apps.orders.models import Order, OrderItem, OrderItemEvent
from apps.orders.services import input_escalation_cutoff, renewed_items
from apps.payments.models import Payment, Refund

logger = logging.getLogger(__name__)

# Events that belong in the operator channel. Customer-side reminders and unpaid emails stay out.
WATCHED_EVENTS = frozenset(
    {
        "payment_confirmed",
        "payment_undone",
        "customer_input_received",
        "delivery_completed",
        "customer_claim",
        "item_cancelled",
        "item_refunded",
        "refund_returned",
    }
)
DAILY_REPORT_TTL_SECONDS = 36 * 3600


def _toman(amount: Decimal | int) -> str:
    return f"{format_toman(amount, with_unit=False)} تومان"


def _order_ref(order_number: int) -> str:
    return f"#{to_persian_digits(order_number)}"


def _item_label(item: OrderItem) -> str:
    product = str(item.product_snapshot.get("name") or "")
    plan_title = str(item.product_snapshot.get("plan_title") or "")
    if product and plan_title:
        return f"{isolate_ltr(product)} · {plan_title}"
    return isolate_ltr(product) or plan_title


def _moment(dt: datetime) -> str:
    local = timezone.localtime(dt, TEHRAN)
    return f"{format_jalali(local)}، ساعت {to_persian_digits(local.strftime('%H:%M'))}"


def _order_panel_url(order_id: int) -> str:
    return panel_url("admin:orders_order_change", order_id)


def enqueue_event(
    event_name: str,
    occurrence_id: int,
    order_id: int,
    *,
    item_id: int | None = None,
    due_at: datetime | None = None,
) -> None:
    """Queue a background Telegram card for an operational order event when configured."""
    if event_name not in WATCHED_EVENTS or not operator_telegram_configured():
        return
    from apps.orders.tasks import send_operator_order_event

    try:
        send_operator_order_event(event_name, occurrence_id, order_id, item_id)
    except Exception as error:  # noqa: BLE001 - never break a committed order flow
        logger.warning(
            "operator event task not queued event=%s order=%s error=%s",
            event_name,
            order_id,
            type(error).__name__,
        )


def build_order_event(
    event_name: str,
    occurrence_id: int,
    order_id: int,
    *,
    item_id: int | None = None,
) -> tuple[str, bool, list[list[dict[str, Any]]] | None] | None:
    """Return `(html, silent, buttons)` for an order event, or None if no longer applicable."""
    order = Order.objects.filter(pk=order_id).first()
    if order is None:
        return None
    url = _order_panel_url(order.pk)

    if event_name == "payment_confirmed":
        return _build_payment_confirmed(order, occurrence_id, url)
    if event_name == "payment_undone":
        return _build_payment_undone(order, occurrence_id, url)
    if item_id is None:
        return None
    item = OrderItem.objects.filter(pk=item_id, order_id=order.pk).defer("customer_input").first()
    if item is None:
        return None
    event = OrderItemEvent.objects.filter(pk=occurrence_id, order_item_id=item.pk).first()

    if event_name == "customer_input_received":
        return _build_input_received(order, item, url)
    if event_name == "delivery_completed":
        return _build_delivery_completed(order, item, event, url)
    if event_name == "customer_claim":
        return _build_customer_claim(order, item, event, url)
    if event_name == "item_cancelled":
        return _build_item_cancelled(order, item, event, url)
    if event_name == "item_refunded":
        return _build_item_refunded(order, item, url)
    if event_name == "refund_returned":
        return _build_refund_returned(order, item, url)
    return None


def _build_payment_confirmed(
    order: Order, payment_id: int, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    payment = Payment.objects.filter(pk=payment_id, order_id=order.pk).first()
    amount = payment.amount if payment is not None else order.total_amount
    items = list(order.items.defer("customer_input").order_by("pk"))
    item_summaries = [_item_label(it) for it in items[:4]]
    if len(items) > 4:
        item_summaries.append(f"و {to_persian_digits(len(items) - 4)} مورد دیگر")
    queued = sum(1 for it in items if it.status == OrderItem.Status.QUEUED)
    awaiting = sum(1 for it in items if it.status == OrderItem.Status.AWAITING_INPUT)
    if queued and awaiting:
        queue_note = (
            f"{to_persian_digits(queued)} مورد آماده‌ی تحویل، "
            f"{to_persian_digits(awaiting)} مورد در انتظار اطلاعات مشتری"
        )
    elif awaiting:
        queue_note = f"{to_persian_digits(awaiting)} مورد در انتظار اطلاعات مشتری"
    else:
        queue_note = f"{to_persian_digits(queued or len(items))} مورد آماده‌ی تحویل"
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("مبلغ پرداختی", _toman(amount)),
        ("محصولات", "، ".join(item_summaries)),
        ("وضعیت صف", queue_note),
    ]
    msg = event_card(emoji.AMOUNT, "سفارش جدید پرداخت شد", rows)
    return msg, False, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="primary")


def _build_payment_undone(
    order: Order, payment_id: int, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    payment = Payment.objects.filter(pk=payment_id, order_id=order.pk).first()
    rows = [("سفارش", _order_ref(order.order_number))]
    if payment is not None:
        rows.append(("مبلغ", _toman(payment.amount)))
        if payment.undo_reason:
            rows.append(("علت", payment.undo_reason))
    msg = event_card(emoji.UNDO, "ثبت پرداخت لغو شد", rows)
    return msg, False, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="danger")


def _build_input_received(
    order: Order, item: OrderItem, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصول", _item_label(item)),
        ("وضعیت", "اطلاعات فعال‌سازی ثبت شد و محصول آماده‌ی تحویل است"),
    ]
    if item.due_at is not None:
        rows.append(("مهلت تحویل", _moment(item.due_at)))
    msg = event_card(emoji.INPUT, "اطلاعات مشتری ثبت شد", rows)
    return msg, False, panel_button(f"{emoji.ORDER} تحویل در پنل", url, style="primary")


def _build_delivery_completed(
    order: Order, item: OrderItem, event: OrderItemEvent | None, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    is_replacement = (
        event is not None and event.from_status == OrderItem.Status.REPLACEMENT_REQUESTED
    )
    title = "تعویض ثبت شد" if is_replacement else "تحویل ثبت شد"
    icon = emoji.RENEW if is_replacement else emoji.DELIVERED
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصول", _item_label(item)),
    ]
    if item.actual_cost is not None:
        net_paid = item.price_snapshot - item.discount_share
        profit = net_paid - item.actual_cost
        rows.append(("قیمت تأمین واقعی", _toman(item.actual_cost)))
        rows.append(("سود این مورد", _toman(profit)))
    if item.expires_at is not None:
        rows.append(("پایان اشتراک", format_jalali(item.expires_at)))
    msg = event_card(icon, title, rows)
    # Operator just performed this action; keep the channel quiet.
    return msg, True, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="primary")


def _build_customer_claim(
    order: Order, item: OrderItem, event: OrderItemEvent | None, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    reason = ""
    if event is not None and event.claim_reason in OrderItemEvent.ClaimReason.values:
        reason = str(OrderItemEvent.ClaimReason(event.claim_reason).label)
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصول", _item_label(item)),
    ]
    if reason:
        rows.append(("دلیل", reason))
    msg = event_card(
        emoji.CLAIM,
        "درخواست تعویض جدید",
        rows,
        footer="جزئیات درخواست را در پنل ببینید.",
    )
    return msg, False, panel_button(f"{emoji.ORDER} بررسی درخواست", url, style="danger")


def _build_item_cancelled(
    order: Order, item: OrderItem, event: OrderItemEvent | None, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    by_system = event is not None and event.actor == OrderItemEvent.Actor.SYSTEM
    refund = Refund.objects.filter(order_item=item).order_by("-pk").first()
    reason_label = item.get_cancel_reason_display() if item.cancel_reason else ""
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصول", _item_label(item)),
    ]
    if reason_label:
        rows.append(("علت", str(reason_label)))
    if refund is not None:
        rows.append(("بازپرداخت در انتظار واریز", _toman(refund.amount)))
    else:
        rows.append(("بازپرداخت", "ندارد"))
    title = "لغو خودکار به‌علت نرسیدن اطلاعات" if by_system else "محصول لغو شد"
    msg = event_card(emoji.CANCEL, title, rows)
    return msg, not by_system, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="primary")


def _build_item_refunded(
    order: Order, item: OrderItem, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    refund = (
        Refund.objects.filter(order_item=item, status=Refund.Status.EXECUTED)
        .order_by("-pk")
        .first()
    )
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصول", _item_label(item)),
    ]
    if refund is not None:
        rows.append(("مبلغ واریزشده", _toman(refund.amount)))
    msg = event_card(emoji.REFUND, "بازپرداخت واریز شد", rows)
    return msg, True, panel_button(f"{emoji.ORDER} مشاهده‌ی سفارش", url, style="primary")


def _build_refund_returned(
    order: Order, item: OrderItem, url: str
) -> tuple[str, bool, list[list[dict[str, Any]]] | None]:
    refund = Refund.objects.filter(order_item=item).order_by("-pk").first()
    rows = [
        ("سفارش", _order_ref(order.order_number)),
        ("محصول", _item_label(item)),
    ]
    if refund is not None:
        rows.append(("مبلغ بدهی مجدد", _toman(refund.amount)))
    msg = event_card(
        emoji.LIMITED,
        "واریز بازپرداخت برگشت خورد",
        rows,
        footer="این مبلغ دوباره در صف بازپرداخت قرار گرفت.",
    )
    return msg, False, panel_button(f"{emoji.ORDER} بررسی بازپرداخت", url, style="danger")


def deliver_order_event(
    event_name: str,
    occurrence_id: int,
    order_id: int,
    *,
    item_id: int | None = None,
) -> bool:
    """Build and send one operational event card; raises nothing, returns True on success."""
    if not operator_telegram_configured():
        return True
    built = build_order_event(event_name, occurrence_id, order_id, item_id=item_id)
    if built is None:
        return True
    message, silent, buttons = built
    return send_operator_event(
        f"operator order event ({event_name}, order={order_id}, occ={occurrence_id})",
        message,
        silent=silent,
        buttons=buttons,
    )


def _tehran_day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=TEHRAN)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=TEHRAN)
    return start, end


def build_daily_report(
    *, day: date | None = None, now: datetime | None = None
) -> tuple[str, list[list[dict[str, Any]]] | None]:
    """Assemble the end-of-day operational ledger for a Tehran calendar day (counts & totals only)."""
    ref = now or timezone.now()
    report_day = day or timezone.localtime(ref, TEHRAN).date()
    start, end = _tehran_day_bounds(report_day)

    # 1. Today's money & sales
    verified_today = Payment.objects.filter(
        status=Payment.Status.VERIFIED, verified_at__gte=start, verified_at__lt=end
    )
    paid_orders_count = verified_today.count()
    revenue_today: Decimal = verified_today.aggregate(total=Sum("amount"))["total"] or Decimal(0)
    discount_today: Decimal = Order.objects.filter(
        pk__in=verified_today.values("order_id")
    ).aggregate(total=Sum("discount_amount"))["total"] or Decimal(0)

    # 2. Today's deliveries, replacements, profit, claims, cancellations, refunds
    delivered_items_today = OrderItem.objects.filter(
        delivered_at__gte=start, delivered_at__lt=end
    ).defer("customer_input")
    delivered_count = delivered_items_today.count()
    costed = delivered_items_today.filter(actual_cost__isnull=False)
    costed_count = costed.count()
    profit_today: Decimal = costed.aggregate(
        total=Sum(F("price_snapshot") - F("discount_share") - F("actual_cost"))
    )["total"] or Decimal(0)
    replaced_count = OrderItemEvent.objects.filter(
        created_at__gte=start,
        created_at__lt=end,
        from_status=OrderItem.Status.REPLACEMENT_REQUESTED,
        to_status=OrderItem.Status.DELIVERED,
    ).count()
    claims_today = OrderItemEvent.objects.filter(
        created_at__gte=start,
        created_at__lt=end,
        actor=OrderItemEvent.Actor.CUSTOMER,
        to_status=OrderItem.Status.REPLACEMENT_REQUESTED,
    ).count()
    cancelled_today = (
        OrderItemEvent.objects.filter(
            created_at__gte=start,
            created_at__lt=end,
            to_status=OrderItem.Status.CANCELLED,
        )
        .exclude(from_status=OrderItem.Status.PENDING_PAYMENT)
        .count()
    )
    refunds_paid_today = Refund.objects.filter(
        status=Refund.Status.EXECUTED, executed_at__gte=start, executed_at__lt=end
    )
    refunds_paid_count = refunds_paid_today.count()
    refunds_paid_amount: Decimal = refunds_paid_today.aggregate(total=Sum("amount"))[
        "total"
    ] or Decimal(0)

    # 3. Live open queues right now
    queued_qs = OrderItem.objects.filter(status=OrderItem.Status.QUEUED)
    queued_count = queued_qs.count()
    overdue_count = queued_qs.filter(due_at__lt=ref, sla_paused_at__isnull=True).count()

    awaiting_qs = OrderItem.objects.filter(status=OrderItem.Status.AWAITING_INPUT)
    awaiting_count = awaiting_qs.count()
    escalated_count = awaiting_qs.filter(
        input_requested_at__lt=input_escalation_cutoff(ref)
    ).count()

    open_claims_count = OrderItem.objects.filter(
        status=OrderItem.Status.REPLACEMENT_REQUESTED
    ).count()
    owed_refunds = Refund.objects.filter(status=Refund.Status.OWED)
    owed_count = owed_refunds.count()
    owed_amount: Decimal = owed_refunds.aggregate(total=Sum("amount"))["total"] or Decimal(0)

    renewals_7d = (
        OrderItem.objects.filter(
            status=OrderItem.Status.DELIVERED,
            plan__product__renewable=True,
            expires_at__gte=report_day,
            expires_at__lte=report_day + timedelta(days=7),
        )
        .exclude(pk__in=renewed_items().values("pk"))
        .count()
    )

    # 4. System health: unread supplier alerts & messaging quotas
    unread_alerts = SupplierAlert.objects.filter(acknowledged_at__isnull=True)
    unread_total = unread_alerts.count()
    unread_urgent = unread_alerts.filter(severity=SupplierAlert.Severity.URGENT).count()

    latest_mail = MailCycleReading.objects.order_by("-started_at").first()
    latest_sms = SmsCreditReading.objects.order_by("-started_at").first()

    # Format clean sections
    title = f"گزارش روزانه‌ی پرم‌شاپ · {format_jalali(report_day)}"
    parts = [f"<b>{emoji.REPORT} {escape(title)}</b>"]

    # Section 1: Today's activity
    sales_lines: list[str] = []
    if paid_orders_count:
        line = f"سفارش پرداخت‌شده: {to_persian_digits(paid_orders_count)} · {_toman(revenue_today)}"
        if discount_today:
            line += f" (تخفیف: {_toman(discount_today)})"
        sales_lines.append(line)
    else:
        sales_lines.append("سفارش پرداخت‌شده: ۰")

    if delivered_count or replaced_count:
        deliv = f"تحویل‌شده: {to_persian_digits(delivered_count)}"
        if replaced_count:
            deliv += f" · تعویض: {to_persian_digits(replaced_count)}"
        sales_lines.append(deliv)
        if costed_count:
            sales_lines.append(f"سود برآوردی تحویل‌های امروز: {_toman(profit_today)}")
    else:
        sales_lines.append("تحویل‌شده: ۰")

    if claims_today:
        sales_lines.append(f"درخواست تعویض جدید: {to_persian_digits(claims_today)}")
    if cancelled_today:
        sales_lines.append(f"لغو پس از پرداخت: {to_persian_digits(cancelled_today)}")
    if refunds_paid_count:
        sales_lines.append(
            f"بازپرداخت واریزشده: {to_persian_digits(refunds_paid_count)} · {_toman(refunds_paid_amount)}"
        )
    parts.append(
        f"<b>{emoji.AMOUNT} عملکرد امروز</b>\n<blockquote>"
        + "\n".join(escape(x) for x in sales_lines)
        + "</blockquote>"
    )

    # Section 2: Current open queue
    queue_lines: list[str] = []
    if queued_count:
        q_text = f"آماده‌ی تحویل: {to_persian_digits(queued_count)}"
        if overdue_count:
            q_text += f" ({to_persian_digits(overdue_count)} تأخیردار)"
        queue_lines.append(q_text)
    if awaiting_count:
        a_text = f"در انتظار اطلاعات مشتری: {to_persian_digits(awaiting_count)}"
        if escalated_count:
            a_text += f" ({to_persian_digits(escalated_count)} بیش از ۷ روز)"
        queue_lines.append(a_text)
    if open_claims_count:
        queue_lines.append(f"درخواست تعویض باز: {to_persian_digits(open_claims_count)}")
    if owed_count:
        queue_lines.append(
            f"بازپرداخت در انتظار واریز: {to_persian_digits(owed_count)} · {_toman(owed_amount)}"
        )
    if renewals_7d:
        queue_lines.append(f"تمدیدهای ۷ روز آینده: {to_persian_digits(renewals_7d)}")
    if not queue_lines:
        queue_lines.append("همه‌ی صف‌ها خالی است.")
    parts.append(
        f"<b>{emoji.COPY} وضعیت صف</b>\n<blockquote>"
        + "\n".join(escape(x) for x in queue_lines)
        + "</blockquote>"
    )

    # Section 3: Health (only when there are unread alerts or provider readings)
    health_lines: list[str] = []
    if unread_total:
        h = f"هشدار تأمین‌کننده خوانده‌نشده: {to_persian_digits(unread_total)}"
        if unread_urgent:
            h += f" ({to_persian_digits(unread_urgent)} مهم)"
        health_lines.append(h)
    if latest_sms is not None:
        if latest_sms.outcome == SmsCreditReading.Outcome.FAILED:
            health_lines.append("اعتبار پیامک: نتوانستیم بخوانیم")
        elif latest_sms.credit is not None:
            health_lines.append(f"اعتبار پیامک: {to_persian_digits(f'{int(latest_sms.credit):,}')}")
    if (
        latest_mail is not None
        and latest_mail.allowance is not None
        and latest_mail.used is not None
    ):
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


def send_daily_report(
    *, day: date | None = None, now: datetime | None = None, force: bool = False
) -> bool:
    """Post the daily report once per Tehran day (silent) to the private events channel."""
    if not operator_telegram_configured():
        return True
    ref = now or timezone.now()
    report_day = day or timezone.localtime(ref, TEHRAN).date()
    dedupe_key = f"operator-events:daily-report:{report_day.isoformat()}"
    if not force and not cache.add(dedupe_key, True, timeout=DAILY_REPORT_TTL_SECONDS):
        return True
    message, buttons = build_daily_report(day=report_day, now=ref)
    sent = send_operator_event(
        f"daily events report ({report_day.isoformat()})",
        message,
        silent=True,
        buttons=buttons,
    )
    if not sent and not force:
        cache.delete(dedupe_key)
    return sent
