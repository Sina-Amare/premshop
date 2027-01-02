import logging
from datetime import date, datetime, timedelta
from smtplib import (
    SMTPConnectError,
    SMTPException,
    SMTPRecipientsRefused,
    SMTPServerDisconnected,
)
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import CharField, Exists, F, OuterRef, QuerySet, Value
from django.db.models.functions import Cast, Concat
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.cart.services import renewable
from apps.catalog.models import Product
from apps.core import email_log, support, telegram, workers
from apps.core import telegram_emoji as emoji
from apps.core.email import render_email, send_templated_email
from apps.core.email_log import MailQuotaExceeded
from apps.core.formatting import to_persian_digits
from apps.core.panel_links import panel_url
from apps.core.richtext import absolute_markdown_links
from apps.notifications.models import MAYBE_SENT, ConfirmationSweep, Notification
from apps.orders import status as order_status
from apps.orders.models import Order, OrderItem, OrderItemEvent
from apps.orders.services import RENEWABLE, kept_until, renewed_items
from apps.payments.models import Payment, ReturnedTransfer

logger = logging.getLogger(__name__)
_DELAYS = (60, 300, 900, 3600, 21600)
# Tries go on every six hours this long: the country has been cut off for nine days at a time.
_KEEP_TRYING = timedelta(days=10)
# Mail older than all the delays waited out an outage. So many go a day, half of the part of the
# allowance that paid orders are sure of; the other half stays for the orders of the day.
_LATE = timedelta(seconds=sum(_DELAYS))
_LATE_A_DAY = email_log.DAILY_UNPAID // 2
# A message that may have arrived is sent once more only, so whatever lost its answer gets time.
_MAYBE_SENT_WAIT = 3600
_FALLBACK_DELAY = timedelta(minutes=15)
_ABOUT_DETAILS = (
    Notification.Template.INPUT,
    Notification.Template.INPUT_REMINDER,
    Notification.Template.INPUT_FINAL,
)


def _order_url(order_number: int) -> str:
    return settings.SITE_URL.rstrip("/") + reverse("order-detail", args=[order_number])


# The part of the order page each notice is about.
_SECTIONS: dict[str, str] = {
    Notification.Template.INPUT: "#order-input",
    Notification.Template.INPUT_REMINDER: "#order-input",
    Notification.Template.INPUT_FINAL: "#order-input",
    Notification.Template.DELIVERY: "#order-delivery",
    Notification.Template.REJECTION: "#order-requests",
}


def _order_button(row: Notification) -> list[list[dict[str, Any]]]:
    # A row keeps only its text, so a notice's buttons are built as it is sent.
    text, url = f"{emoji.ORDER} مشاهده‌ی سفارش", _order_url(row.order.order_number)
    url += _SECTIONS.get(row.template_name, "")
    if row.template_name == Notification.Template.RENEWAL:
        text, url = f"{emoji.RENEW} تمدید اشتراک", url + _renew_anchor(row.dedupe_key)
    copy = {"text": f"{emoji.COPY} کپی شماره", "copy_text": {"text": str(row.order.order_number)}}
    return [[{"text": text, "url": url, "style": "primary"}, copy]]


def _notice_effect(row: Notification) -> str | None:
    if row.template_name in (Notification.Template.PAYMENT, Notification.Template.DELIVERY):
        return telegram.CONFETTI_EFFECT_ID
    return None


def _renew_anchor(key: str) -> str:
    """The order page's renewal control for the item a reminder's key names first."""
    return "#renew-" + key.split(":")[1].split("-")[0]


def _key(template_name: str, occurrence_id: int | str, user_id: int, channel: str) -> str:
    return f"{template_name}:{occurrence_id}:user:{user_id}:{channel}"


def _occurrence(key: str) -> int:
    """The history row a notice was made for, read back from `_key`."""
    return int(key.split(":")[1])


def _superseded(event_id: int) -> bool:
    """The notice's item has changed since: for a delay a pause, a details request, a delivery,
    a cancellation or a newer delay, so the new time it names is no longer true; for a word
    about details, the details or a cancellation; for a claim, its answer; for an undone payment,
    the real one or the order's end."""
    return OrderItemEvent.objects.filter(order_item__events__pk=event_id, pk__gt=event_id).exists()


def _moved_on_to(event_id: int, status: str) -> bool:
    """The item has gone to this status since: a refund's money came back or was sent again."""
    return OrderItemEvent.objects.filter(
        order_item__events__pk=event_id, pk__gt=event_id, to_status=status
    ).exists()


def _stale_delay(row: Notification) -> bool:
    """Overtaken, or the new time it promises has passed. Locks the delay's item until this send
    commits, so nothing can change it between this check and the provider's answer: a holiday
    that starts meanwhile waits."""
    event_id = _occurrence(row.dedupe_key)
    item_id = OrderItemEvent.objects.filter(pk=event_id).values_list("order_item_id", flat=True)
    [due_at] = (
        OrderItem.objects.select_for_update()
        .filter(pk__in=item_id)
        .values_list("due_at", flat=True)
    )
    return _superseded(event_id) or (due_at is not None and due_at <= timezone.now())


def _stale_renewal(row: Notification) -> bool:
    """What its key names is over: the subscription no longer ends on that day, the buyer has
    renewed, or the day has come. The last day has a reminder of its own."""
    item_id, ends, week = row.dedupe_key.split(":")[1].split("-")
    left = (date.strptime(ends, "%Y%m%d") - timezone.localdate()).days
    if left < 0 or (left == 0 and week != "0"):
        return True
    still = OrderItem.objects.filter(
        pk=int(item_id),
        status=OrderItem.Status.DELIVERED,
        expires_at=timezone.localdate() + timedelta(days=left),
    )
    return not still.exclude(pk__in=renewed_items().values("pk")).exists()


def _outdated(row: Notification) -> bool:
    """What the notice says is no longer true: how to pay for an order of which nothing stands,
    a payment since undone, or the wait for one that has ended, the time a delay names, details
    that have come, a claim that has its answer, a subscription that has ended or been renewed,
    a refund the bank has sent back, or its return once the money went out again, or the
    cancellation of an unpaid order that a late payment has opened again."""
    if row.template_name == Notification.Template.PURCHASE:
        over = (OrderItem.Status.CANCELLED, OrderItem.Status.REFUNDED)
        return not OrderItem.objects.filter(order=row.order_id).exclude(status__in=over).exists()
    if row.template_name == Notification.Template.DELAY:
        return _stale_delay(row)
    if row.template_name == Notification.Template.PAYMENT:
        return Payment.objects.filter(
            pk=_occurrence(row.dedupe_key), status=Payment.Status.UNDONE
        ).exists()
    if row.template_name in (
        *_ABOUT_DETAILS,
        Notification.Template.CLAIM,
        Notification.Template.PAYMENT_UNDONE,
    ):
        return _superseded(_occurrence(row.dedupe_key))
    if row.template_name == Notification.Template.RENEWAL:
        return _stale_renewal(row)
    if row.template_name == Notification.Template.REFUND:
        return _moved_on_to(_occurrence(row.dedupe_key), OrderItem.Status.CANCELLED)
    if row.template_name == Notification.Template.REFUND_RETURNED:
        return _moved_on_to(_occurrence(row.dedupe_key), OrderItem.Status.REFUNDED)
    return (
        row.template_name == Notification.Template.CANCELLATION
        and OrderItemEvent.objects.filter(
            order_item__order_id=row.order_id,
            pk__gt=_occurrence(row.dedupe_key),
            from_status=OrderItem.Status.CANCELLED,
            to_status=OrderItem.Status.QUEUED,
        ).exists()
    )


def _drop(row: Notification) -> None:
    # Not an attempt: nothing was sent, and nothing should be sent again.
    row.status, row.next_attempt_at, row.last_error_class = "failed", None, "superseded"


def drop_superseded_delay_notices() -> int:
    """The minute run's sweep: a superseded delay fails now, not at its next retry."""
    dropped = 0
    with transaction.atomic():
        pending = Notification.objects.select_for_update(skip_locked=True).filter(
            template_name=Notification.Template.DELAY,
            status__in=[Notification.Status.PENDING, Notification.Status.HELD],
        )
        for row in pending:
            if _superseded(_occurrence(row.dedupe_key)):
                _drop(row)
                row.save(update_fields=["status", "next_attempt_at", "last_error_class"])
                dropped += 1
    return dropped


def enqueue_event(
    template_name: str,
    occurrence_id: int | str,
    order_id: int,
    *,
    item_id: int | None = None,
    due_at: datetime | None = None,
) -> Notification | None:
    if (
        template_name not in Notification.Template.values
        or template_name == "purchase_confirmation"
    ):
        raise ValueError("Unknown order notification")
    if template_name == "customer_claim":
        return _enqueue_customer_claim(int(occurrence_id), order_id, item_id)
    if template_name == Notification.Template.DELAY and _superseded(int(occurrence_id)):
        return None
    order = Order.objects.values(
        "user_id",
        "placement_email",
        "order_number",
        "total_amount",
    ).get(pk=order_id)
    context: dict[str, Any] = {
        "order_number": order["order_number"],
        "order_url": _order_url(order["order_number"]) + _SECTIONS.get(template_name, ""),
        "amount": order["total_amount"],
        "due_at": due_at,
    }
    rows = OrderItem.objects.filter(order_id=order_id).select_related("order", "refund")
    rows = rows.defer("customer_input")
    items = [rows.get(pk=item_id)] if item_id is not None else list(rows)
    if item_id is not None:
        facts = items[0].product_snapshot
        context.update(
            product_name=facts["name"],
            plan_title=facts["plan_title"],
            cancel_reason=items[0].cancel_reason,
        )
    elif template_name == "item_cancelled":
        # An unpaid order's cancellation: no payment, so no refund line, and every product.
        # Read the reason strictly from the triggering event's item — never fall back to
        # items[0], which on a legacy order may have been cancelled earlier for another reason.
        context["products"] = list(dict.fromkeys(one.product_snapshot["name"] for one in items))
        trigger_item_id = (
            OrderItemEvent.objects.filter(pk=int(occurrence_id), order_item__order_id=order_id)
            .values_list("order_item_id", flat=True)
            .first()
            if isinstance(occurrence_id, int)
            or (
                isinstance(occurrence_id, str)
                and occurrence_id.isascii()
                and occurrence_id.isdigit()
            )
            else None
        )
        trigger = next((one for one in items if one.pk == trigger_item_id), None)
        context["cancel_reason"] = trigger.cancel_reason if trigger is not None else ""
    if template_name in ("item_cancelled", "item_refunded"):
        refund = getattr(items[0], "refund", None) if item_id is not None else None
        context["amount"] = refund.amount if refund is not None else 0
        context["partial_refund"] = (
            refund is not None
            and items[0].cancel_reason == OrderItem.CancelReason.WARRANTY_REFUND
            and refund.amount < items[0].paid_amount
        )
    if template_name == Notification.Template.REFUND_RETURNED:
        # One transfer may have paid several of the order's products back.
        kept = ReturnedTransfer.objects.select_related("refund")
        one_of = kept.filter(refund__order_item__events=int(occurrence_id)).latest("pk")
        came_back = {
            row.refund.order_item_id: row.amount
            for row in kept.filter(
                refund__order_item__order_id=order_id, created_at=one_of.created_at
            )
        }
        items = [one for one in items if one.pk in came_back]
        context["products"] = list(dict.fromkeys(one.product_snapshot["name"] for one in items))
        context["amount"] = sum(came_back.values())
    if template_name == Notification.Template.DELIVERY and item_id is not None:
        context["kept_until"] = kept_until(items[0])
        # The same notice brings a replacement, which the customer should not take for news they had.
        context["replacement"] = OrderItemEvent.objects.filter(
            pk=int(occurrence_id), from_status=OrderItem.Status.REPLACEMENT_REQUESTED
        ).exists()
    if template_name == Notification.Template.RENEWAL:
        context["order_url"] += f"#renew-{items[0].pk}"
        context["ends_on"] = ends = items[0].expires_at
        days = (ends - timezone.localdate()).days if ends else 7
        context["ends_today"] = not days
        context["time_left"] = "یک هفته" if days == 7 else f"{to_persian_digits(days)} روز"
    # The state the message reports, in the site's words: its item's, or for a message about
    # the whole order, the state the order leads with.
    now = timezone.now()
    context["pill_state"] = order_status.lead_state(
        [
            order_status.item_state(
                one, getattr(one, "refund", None), one.order.unpaid_expires_at, now
            )
            for one in items
        ]
    )
    subject, text, html = render_email(template_name, context)
    email_key = _key(template_name, occurrence_id, order["user_id"], "email")
    telegram_key = _key(template_name, occurrence_id, order["user_id"], "telegram")
    always_email = template_name == Notification.Template.REFUND
    chat_text = None
    if settings.TELEGRAM_BOT_TOKEN:
        try:
            chat_text = render_to_string(
                "telegram/order_update.html",
                {
                    **context,
                    "subject": subject,
                    "template_name": template_name,
                    "icon": emoji.for_product(items[0].product_snapshot.get("name", "")),
                    "due_at_unix": int(due_at.timestamp()) if due_at else None,
                    "e": emoji,
                    "support": support.details(),
                },
            ).strip()
        except Exception as error:  # noqa: BLE001 - a Telegram problem must never cost the email
            logger.error(
                "telegram notice not rendered order=%s error=%s", order_id, type(error).__name__
            )
    with transaction.atomic():
        buyer = (
            User.objects.select_for_update(no_key=True)
            .values("email", "telegram_id")
            .get(pk=order["user_id"])
        )
        row = Notification.objects.filter(dedupe_key=email_key).first()
        chat = Notification.objects.filter(dedupe_key=telegram_key).first()
        if chat is None and (row is None or always_email) and chat_text and buyer["telegram_id"]:
            chat, _ = Notification.objects.get_or_create(
                dedupe_key=telegram_key,
                defaults={
                    "order_id": order_id,
                    "template_name": template_name,
                    "channel": Notification.Channel.TELEGRAM,
                    "chat_id": buyer["telegram_id"],
                    "text_body": chat_text,
                },
            )
        recipient = order["placement_email"] or buyer["email"]
        if row is None and recipient and (chat is None or always_email or chat.status == "pending"):
            row, _ = Notification.objects.get_or_create(
                dedupe_key=email_key,
                defaults={
                    "order_id": order_id,
                    "template_name": template_name,
                    "recipient": recipient,
                    "subject": subject,
                    "text_body": text,
                    "html_body": html,
                    **(
                        {"status": "held", "next_attempt_at": chat.created_at + _FALLBACK_DELAY}
                        if chat is not None and not always_email
                        else {}
                    ),
                },
            )
    # Send now instead of at the next minute's run, which stays the retry. Imported here
    # because the tasks module imports this one.
    from apps.notifications.tasks import send_order_notifications

    try:
        send_order_notifications()
    except Exception as error:  # noqa: BLE001 - both rows are saved; the minute run sends them
        logger.warning("send now not queued for order %s: %s", order_id, type(error).__name__)
    return row


def _enqueue_customer_claim(
    event_id: int, order_id: int, item_id: int | None
) -> Notification | None:
    if not settings.OPERATOR_ALERT_EMAIL.strip():
        logger.warning(
            "Customer claim alert disabled: OPERATOR_ALERT_EMAIL is blank; event=%s", event_id
        )
        return None
    facts = (
        OrderItemEvent.objects.filter(
            pk=event_id,
            order_item_id=item_id,
            order_item__order_id=order_id,
            actor=OrderItemEvent.Actor.CUSTOMER,
            from_status=OrderItem.Status.DELIVERED,
            to_status=OrderItem.Status.REPLACEMENT_REQUESTED,
            claim_reason__in=OrderItemEvent.ClaimReason.values,
        )
        .values(
            "claim_reason",
            "created_at",
            "order_item__product_snapshot__name",
            "order_item__order__order_number",
        )
        .first()
    )
    if facts is None:
        return None
    context = {
        "reason": OrderItemEvent.ClaimReason(facts["claim_reason"]).label,
        "order_number": facts["order_item__order__order_number"],
        "product_name": facts["order_item__product_snapshot__name"],
        "at": facts["created_at"],
        "panel_url": panel_url("admin:orders_order_change", order_id),
    }
    subject, text, html = render_email("customer_claim", context)
    row, _ = Notification.objects.get_or_create(
        dedupe_key=f"customer_claim:{event_id}:operator:email",
        defaults={
            "order_id": order_id,
            "template_name": "customer_claim",
            "recipient": settings.OPERATOR_ALERT_EMAIL.strip(),
            "subject": subject,
            "text_body": text,
            "html_body": html,
        },
    )
    from apps.notifications.tasks import send_order_notifications

    try:
        send_order_notifications()
    except Exception as error:  # noqa: BLE001 - the minute run retries the saved alert
        logger.warning("Claim sender not queued event=%s error=%s", event_id, type(error).__name__)
    return row


def queue_renewal_reminders() -> int:
    """The daily run, on the Tehran date: a renewable subscription a week before it ends and
    on its last day. The key holds the item, the end date and which of the two it is, so a rerun
    or a second worker finds the rows already there."""
    today = timezone.localdate()
    queued = 0
    # A plan is out of stock while no supplier has it: the week's reminder waits up to four days.
    for days in (7, 6, 5, 4, 3, 0):
        # An item a standing purchase already renews is not ending for the buyer.
        due = (
            OrderItem.objects.filter(
                RENEWABLE,
                status=OrderItem.Status.DELIVERED,
                expires_at=today + timedelta(days=days),
            )
            .exclude(pk__in=renewed_items().values("pk"))
            .defer("customer_input")
            .select_related("plan__product")
            .order_by("pk")
        )
        # The message links to the order page's renewal button, so it waits on the same test.
        for item in due:
            if not renewable(item):
                continue
            item_id, order_id, ends = item.pk, item.order_id, item.expires_at
            occurrence = f"{item_id}-{ends:%Y%m%d}-{7 if days else 0}"
            try:
                queued += (
                    enqueue_event(
                        Notification.Template.RENEWAL, occurrence, order_id, item_id=item_id
                    )
                    is not None
                )
            except Exception as error:  # noqa: BLE001 - one item must not hold back the rest
                logger.error(
                    "Renewal reminder failed item=%s error=%s", item_id, type(error).__name__
                )
    return queued


def discover_customer_claims() -> int:
    if not settings.OPERATOR_ALERT_EMAIL.strip():
        return 0
    existing = Notification.objects.filter(
        dedupe_key=Concat(
            Value("customer_claim:"), Cast(OuterRef("pk"), CharField()), Value(":operator:email")
        )
    )
    # Months of answered claims would spend the day's mail once an address is set.
    answered = OrderItemEvent.objects.filter(
        order_item=OuterRef("order_item"),
        pk__gt=OuterRef("pk"),
        from_status="REPLACEMENT_REQUESTED",
    ).exclude(to_status="REPLACEMENT_REQUESTED")
    claims = (
        OrderItemEvent.objects.filter(
            actor="customer",
            to_status="REPLACEMENT_REQUESTED",
            claim_reason__in=OrderItemEvent.ClaimReason.values,
        )
        .filter(~Exists(existing), ~Exists(answered))
        .order_by("pk")
    )
    created = 0
    for event_id, order_id, item_id in claims.values_list(
        "pk", "order_item__order_id", "order_item_id"
    ).iterator():
        try:
            created += _enqueue_customer_claim(event_id, order_id, item_id) is not None
        except Exception as error:  # noqa: BLE001 - one claim must not hold back the rest
            logger.error(
                "Claim alert discovery failed event=%s error=%s", event_id, type(error).__name__
            )
    return created


def confirmation_context(order: Order) -> dict[str, Any]:
    lines: list[dict[str, Any]] = []
    for facts, price, renews in order.items.order_by("pk").values_list(
        "product_snapshot", "price_snapshot", "renews_id"
    ):
        line = next(
            (line for line in lines if line["snapshot"] == facts and line["price"] == price), None
        )
        if line is not None:
            line["quantity"] += 1
            line["amount"] += price
            continue
        saved = {
            key: facts.get(key, "")
            for key in (
                "name",
                "plan_title",
                "duration_days",
                "delivery_hours",
                "telegram_required",
            )
        }
        saved.update(
            {
                key: absolute_markdown_links(facts.get(key, ""))
                for key in ("full_description", "usage_notes", "refund_note", "delivery_note")
            }
        )
        saved["specs"] = [
            {"title": spec["title"], "value": spec["value"]} for spec in facts.get("specs", [])
        ]
        saved["sections"] = [
            {"title": section.get("title", ""), "body": absolute_markdown_links(section["body"])}
            for section in facts.get("sections", [])
        ]
        lines.append(
            {
                "snapshot": facts,
                "facts": saved,
                "price": price,
                "quantity": 1,
                "amount": price,
                "warranty": order_status.warranty_label(facts, renewal=renews is not None),
                "delivery": str(
                    dict(Product.DeliveryType.choices).get(facts.get("delivery_type"), "")
                ),
            }
        )
    # Only projected purchase fields reach templates; inputs and credentials are never read.
    return {
        "order_number": order.order_number,
        "created_at": order.created_at,
        "order_url": settings.SITE_URL.rstrip("/")
        + reverse("order-detail", args=[order.order_number]),
        "lines": [
            {key: value for key, value in line.items() if key != "snapshot"} for line in lines
        ],
        "policies": [
            {"title": page["title"], "body": absolute_markdown_links(page["body"])}
            for page in order.policy_snapshot.values()
        ],
        "subtotal": order.subtotal,
        "discount_amount": order.discount_amount,
        "discount_code": order.discount_snapshot.get("code", ""),
        "total_amount": order.total_amount,
    }


def render_confirmation(order: Order) -> tuple[str, str, str]:
    return render_email("purchase_confirmation", confirmation_context(order))


def discover_confirmations() -> int:
    existing = Notification.objects.filter(
        order_id=OuterRef("pk"), template_name="purchase_confirmation"
    )
    ids = (
        Order.objects.exclude(placement_email="")
        .filter(~Exists(existing))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    created = 0
    for order_id in ids.iterator():
        try:
            with transaction.atomic():
                order = Order.objects.only(
                    "placement_email",
                    "order_number",
                    "created_at",
                    "policy_snapshot",
                    "subtotal",
                    "discount_amount",
                    "total_amount",
                ).get(pk=order_id)
                subject, text, html = render_confirmation(order)
                _, fresh = Notification.objects.get_or_create(
                    dedupe_key=f"purchase-confirmation:{order.pk}:email",
                    defaults={
                        "order": order,
                        "recipient": order.placement_email,
                        "subject": subject,
                        "text_body": text,
                        "html_body": html,
                    },
                )
                created += fresh
        except (
            Exception
        ) as error:  # noqa: BLE001 — retry this order without blocking other purchases
            logger.error(
                "confirmation creation failed order=%s error=%s", order_id, type(error).__name__
            )
    return created


def _after_failure(
    row: Notification,
    error: str,
    *,
    refused: bool,
    keep_trying: bool,
    maybe_sent: bool,
    wait: int = 0,
) -> None:
    """When the message is tried again, if at all. Nobody can take a message back that arrived
    without a word, so the second one of unknown fate is the last."""
    now = timezone.now()
    sent_before = row.last_error_class.endswith(MAYBE_SENT)
    row.last_error_class = error + (MAYBE_SENT if maybe_sent or sent_before else "")
    over = row.attempts >= len(_DELAYS) and (
        not keep_trying or now >= row.created_at + _KEEP_TRYING
    )
    if refused or over or (maybe_sent and sent_before):
        row.attempts += 1
        row.status, row.next_attempt_at = "failed", None
        return
    # The column holds six tries at most, so the count stands still while the last delay repeats.
    row.attempts = min(row.attempts + 1, len(_DELAYS))
    wait = max(_DELAYS[row.attempts - 1], wait, _MAYBE_SENT_WAIT if maybe_sent else 0)
    row.next_attempt_at = now + timedelta(seconds=wait)


def _out_of_reach(error: Exception) -> bool:
    """No connection, or none that lasted: nothing about this message, so the next one would
    only wait the same time out. An SMTP answer is an OSError too."""
    return isinstance(error, SMTPServerDisconnected | SMTPConnectError) or (
        isinstance(error, OSError) and not isinstance(error, SMTPException)
    )


def _due_unpaid_mail(now: datetime) -> QuerySet[Notification]:
    """The due mail about orders nobody has paid for."""
    return Notification.objects.filter(
        channel="email",
        status="pending",
        next_attempt_at__lte=now,
        template_name__in=email_log.UNPAID,
    ).exclude(order__payments__status="verified")


def _late_share_spent(now: datetime) -> bool:
    return (
        Notification.objects.filter(
            channel="email",
            sent_at__gt=now - timedelta(hours=24),
            created_at__lt=F("sent_at") - _LATE,
        ).count()
        >= _LATE_A_DAY
    )


def send_due_notifications() -> int:
    ConfirmationSweep.objects.get_or_create(pk=1)
    sent = 0
    while True:
        # Many messages and a mail service that does not answer take longer than a program may
        # stay silent, and the panel would call it off while it works.
        workers.mark_seen(workers.ORDERS)
        # Each result commits before the next SMTP call; a crash may duplicate only its current row.
        with transaction.atomic():
            # A run that waited here for another's send would hold the worker's second thread.
            sweep = (
                ConfirmationSweep.objects.select_for_update(skip_locked=True).filter(pk=1).first()
            )
            if sweep is None:
                return sent
            now = timezone.now()
            if sweep.quota_wait_until and sweep.quota_wait_until > now:
                return sent
            row = (
                Notification.objects.select_for_update(skip_locked=True)
                .filter(channel="email", status="pending", next_attempt_at__lte=now)
                .order_by("next_attempt_at", "pk")
                .first()
            )
            if row is None:
                return sent
            if _outdated(row):
                _drop(row)
                row.save()
                continue
            unpaid = _due_unpaid_mail(now)
            if unpaid.filter(pk=row.pk).exists() and email_log.unpaid_share_spent():
                # Only these wait, without an attempt; the mail of paid orders goes on.
                unpaid.update(next_attempt_at=now + timedelta(minutes=15))
                continue
            if row.created_at < now - _LATE and _late_share_spent(now):
                Notification.objects.filter(
                    channel="email",
                    status="pending",
                    next_attempt_at__lte=now,
                    created_at__lt=now - _LATE,
                ).update(next_attempt_at=now + timedelta(minutes=15))
                continue
            out_of_reach = False
            try:
                accepted = send_templated_email(
                    row.template_name,
                    to=[row.recipient],
                    context={},
                    rendered_parts=(row.subject, row.text_body, row.html_body),
                )
                if not accepted:
                    raise SMTPException("Order email was not accepted")
            except MailQuotaExceeded:
                wait = timezone.now() + timedelta(minutes=15)
                sweep.quota_wait_until = wait
                sweep.save(update_fields=["quota_wait_until"])
                Notification.objects.filter(
                    channel="email", status="pending", next_attempt_at__lte=timezone.now()
                ).update(next_attempt_at=wait)
                return sent
            except Exception as error:  # noqa: BLE001 - keep only the class and numeric SMTP status
                out_of_reach = _out_of_reach(error)
                row.smtp_code = email_log.reply_code(error)
                row.last_attempt_at = timezone.now()
                # Only a refused recipient is about this message; login, sender, DATA
                # and connection 5xx describe the shop's account and may clear later.
                permanent = (
                    isinstance(error, SMTPRecipientsRefused)
                    and bool(error.recipients)
                    and all(500 <= response[0] < 600 for response in error.recipients.values())
                )
                _after_failure(
                    row,
                    type(error).__name__,
                    refused=permanent and row.template_name != "purchase_confirmation",
                    keep_trying=isinstance(error, OSError)
                    and not isinstance(error, SMTPRecipientsRefused),
                    maybe_sent=getattr(error, "uncertain", False),
                )
            else:
                row.attempts += 1
                row.last_attempt_at = row.sent_at = timezone.now()
                row.status = "sent"
                row.next_attempt_at = None
                row.last_error_class = ""
                row.smtp_code = None
                sent += 1
            row.save()
            if out_of_reach:
                return sent


def _email_key(row: Notification) -> str:
    """The email that says the same as this Telegram notice."""
    return row.dedupe_key.removesuffix(":telegram") + ":email"


def _finish_fallback(row: Notification, status: Notification.Status, now: datetime) -> int:
    return Notification.objects.filter(
        dedupe_key=_email_key(row),
        status=Notification.Status.HELD,
    ).update(
        status=status,
        next_attempt_at=now if status == Notification.Status.PENDING else None,
        last_error_class="superseded" if status == Notification.Status.FAILED else "",
    )


def release_due_fallbacks() -> int:
    now = timezone.now()
    keys = Notification.objects.filter(
        status=Notification.Status.HELD, next_attempt_at__lte=now
    ).values_list("dedupe_key", flat=True)
    released = 0
    for key in list(keys):
        with transaction.atomic():
            row = (
                Notification.objects.select_for_update(skip_locked=True)
                .filter(dedupe_key=key.removesuffix(":email") + ":telegram")
                .first()
            )
            if row is not None:
                released += _finish_fallback(row, Notification.Status.PENDING, now)
    return released


def send_due_telegram() -> int:
    if not settings.TELEGRAM_BOT_TOKEN:
        return 0
    sent = 0
    while True:
        workers.mark_seen(workers.ORDERS)
        with transaction.atomic():
            row = (
                Notification.objects.select_for_update(skip_locked=True, of=("self",))
                .select_related("order")
                .filter(channel="telegram", status="pending", next_attempt_at__lte=timezone.now())
                .order_by("next_attempt_at", "pk")
                .first()
            )
            if row is None:
                return sent
            # The customer row lock order services already take: an unlink or relink waits
            # for this send, so no message reaches a chat unlinked between check and send.
            current = (
                User.objects.select_for_update(no_key=True)
                .filter(pk=row.order.user_id)
                .values_list("telegram_id", flat=True)
                .first()
            )
            if _outdated(row):
                _drop(row)
                row.save()
                _finish_fallback(row, Notification.Status.FAILED, timezone.now())
                continue
            row.last_attempt_at = timezone.now()
            out_of_reach = False
            if current is None or current != row.chat_id:
                row.status, row.next_attempt_at = "failed", None
                row.attempts += 1
                row.last_error_class = "binding_changed"
            else:
                asking = row.last_error_class.endswith(MAYBE_SENT)
                try:
                    if asking:
                        # A relay in front of Telegram may fail every call: not worth the last send.
                        telegram.call("getMe", {})
                        asking = False
                    telegram.send_message(
                        current,
                        row.text_body,
                        buttons=_order_button(row),
                        rich=True,
                        effect_id=_notice_effect(row),
                    )
                except telegram.TelegramError as error:
                    out_of_reach = error.status is None
                    # 400 and 403 are about this chat or message (bot blocked, chat gone);
                    # 401, 5xx and timeouts are the shop's side and may clear.
                    _after_failure(
                        row,
                        f"TelegramError {error.status or 'network'}",
                        refused=error.status in (400, 403) and not asking,
                        # Once its email has gone, old news need not come here as well.
                        keep_trying=not Notification.objects.filter(
                            dedupe_key=_email_key(row), status="sent"
                        ).exists(),
                        maybe_sent=error.uncertain and not asking,
                        wait=error.retry_after or 0,
                    )
                else:
                    row.status, row.sent_at, row.next_attempt_at = "sent", timezone.now(), None
                    row.attempts += 1
                    row.last_error_class = ""
                    sent += 1
            row.save()
            if row.status in (Notification.Status.SENT, Notification.Status.FAILED):
                release = row.sent_at is None or row.sent_at >= row.created_at + _FALLBACK_DELAY
                status = Notification.Status.PENDING if release else Notification.Status.SKIPPED
                _finish_fallback(row, status, timezone.now())
            if out_of_reach:
                return sent  # out of reach for the others too, and the mail goes after them
