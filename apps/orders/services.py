"""Locked purchase facts and whole-order resource release."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from ipaddress import ip_address
from typing import Any, cast

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet, Sum, TextField
from django.db.models.functions import Cast, Length
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext_lazy

from apps.accounts.models import User
from apps.accounts.otp import GMAIL_ERROR, normalize_digits, normalize_gmail
from apps.catalog.inputs import normalize_customer_input
from apps.catalog.models import Plan, Product, ProductSection
from apps.catalog.pricing import effective_price
from apps.cms.models import Page
from apps.core import events, support
from apps.core.formatting import (
    format_jalali,
    panel_jalali,
    to_latin_digits,
    to_persian_digits,
)
from apps.orders import holiday
from apps.orders import status as order_status
from apps.orders.clock import TEHRAN, delivery_deadline, in_support_window, resumed_deadline
from apps.orders.models import (
    SUPPLIER_HOLD,
    SUPPORT_ALPHABET,
    ClaimDetail,
    CredentialAccessLog,
    Delivery,
    DeliveryField,
    DiscountCode,
    DiscountRedemption,
    Order,
    OrderItem,
    OrderItemEvent,
    OrderSupportIdentifier,
    unpaid_deadline,
)
from apps.orders.models import (
    support_token as new_support_token,
)
from apps.payments.models import Payment, Refund

MAX_AMOUNT = Decimal("999999999999")
# The longest message searched for a support identifier. Both forms ask for all the customer wrote.
SUPPORT_TEXT_LIMIT = 2000
# Said on a page that is drawn again, so it already shows what changed.
ITEM_MOVED = gettext_lazy(
    "وضعیت این محصول در همین فاصله عوض شد. آن را ببینید و اگر هنوز لازم است، دوباره ثبت کنید."
)
logger = logging.getLogger(__name__)


def _support_reader(actor: User) -> None:
    if not (
        actor.is_active
        and actor.is_staff
        and (actor.has_perm("orders.view_order") or actor.has_perm("orders.change_order"))
    ):
        raise PermissionDenied


def support_tokens(typed: str) -> list[str]:
    """What may be an identifier in the words the operator typed or pasted, as stored. A whole
    message may hold more of that shape, part of a card number for one, so each is tried."""
    if len(typed) > SUPPORT_TEXT_LIMIT:
        return []
    pasted = to_latin_digits(typed).upper()
    whole = re.sub(r"[\s-]", "", pasted)
    if re.fullmatch(f"[{SUPPORT_ALPHABET}]{{12}}", whole):
        return [whole]
    group = f"[{SUPPORT_ALPHABET}]{{4}}"
    # Found inside each other too: the four digits before it may look like its first group.
    found = re.findall(rf"(?<![0-9A-Z])(?=({group}[\s-]*{group}[\s-]*{group})(?![0-9A-Z]))", pasted)
    return [re.sub(r"[\s-]", "", one) for one in found]


def _is_one_of(identifier: OrderSupportIdentifier, tokens: list[str]) -> bool:
    return any(constant_time_compare(identifier.support_token, token) for token in tokens)


def match_support_token(*, order_id: int, actor: User, support_token: str) -> bool:
    _support_reader(actor)
    identifier = OrderSupportIdentifier.objects.get(order_id=order_id)
    return _is_one_of(identifier, support_tokens(support_token))


def find_support_order(*, actor: User, tokens: list[str], orders: QuerySet[Order]) -> Order | None:
    """The order, among those the operator may see, whose identifier is one of `tokens`."""
    _support_reader(actor)
    # shortcut: identifiers are encrypted at rest, so each is decrypted and compared in turn;
    # add a keyed-hash column to look one up when orders reach the tens of thousands.
    for identifier in (
        OrderSupportIdentifier.objects.filter(order__in=orders).select_related("order").iterator()
    ):
        if _is_one_of(identifier, tokens):
            return identifier.order
    return None


@transaction.atomic
def replace_support_token(
    *, order_id: int, actor: User, expected_support_token: str
) -> OrderSupportIdentifier:
    if not actor.is_active or not actor.is_authenticated:
        raise PermissionDenied
    order = Order.objects.select_for_update().filter(pk=order_id, user_id=actor.pk).first()
    if order is None:
        raise PermissionDenied
    identifier = OrderSupportIdentifier.objects.get(order_id=order.pk)
    if not constant_time_compare(identifier.support_token, expected_support_token):
        raise ValidationError("شناسه‌ی پشتیبانی تغییر کرده است. شناسه‌ی فعلی در همین صفحه است.")
    while constant_time_compare(identifier.support_token, expected_support_token):
        identifier.support_token = new_support_token()
    identifier.save(update_fields=["support_token"])
    return identifier


def _may_reveal(actor: User) -> None:
    if not (
        actor.is_active
        and actor.is_staff
        and (actor.has_perm("orders.view_order") or actor.has_perm("orders.change_order"))
        and (actor.has_perm("orders.view_orderitem") or actor.has_perm("orders.change_orderitem"))
    ):
        raise PermissionDenied


def _log_reveal(
    item_id: int, actor: User, ip: str | None, target: str, source: str = "panel"
) -> None:
    try:
        address = str(ip_address(ip)) if ip else None
    except ValueError:
        address = None
    CredentialAccessLog.objects.create(
        order_item_id=item_id, user=actor, ip=address, target=target, source=source
    )


def reveal_customer_input(*, order_id: int, item_id: int, actor: User, ip: str | None) -> str:
    with transaction.atomic(durable=True):
        _may_reveal(actor)
        item = OrderItem.objects.only("customer_input").get(pk=item_id, order_id=order_id)
        value = item.customer_input
        if value:
            _log_reveal(item_id, actor, ip, CredentialAccessLog.Target.CUSTOMER_INPUT)
    return value


def reveal_claim_detail(
    *, order_id: int, item_id: int, actor: User, ip: str | None, claim_id: int
) -> str:
    """The buyer's words on one replacement request, logged before reading. `claim_id` is the
    request's history row, so the words of one request are never shown as another's."""
    with transaction.atomic(durable=True):
        _may_reveal(actor)
        row = (
            ClaimDetail.objects.filter(
                event_id=claim_id,
                event__order_item_id=item_id,
                event__order_item__order_id=order_id,
                text__isnull=False,
            )
            .only("pk")
            .first()
        )
        if row is None:
            return ""
        _log_reveal(item_id, actor, ip, CredentialAccessLog.Target.CLAIM_DETAIL)
        return ClaimDetail.objects.values_list("text", flat=True).get(pk=row.pk) or ""


DELIVERY_LINES = 6


@dataclass(frozen=True)
class DeliveryLine:
    title: str
    value: str = field(repr=False)


@dataclass(frozen=True)
class DeliveryContent:
    lines: tuple[DeliveryLine, ...]
    note: str = field(repr=False)
    expires_at: date | None = None


def delivery_content(
    lines: Sequence[DeliveryLine], note: str, expires_at: date | None, warranty: str | None = None
) -> DeliveryContent:
    """The one reading of a delivery, shared by its preview and the stored set."""
    # Its warranty ends at expires_at; without one, its retention deadline could not be set.
    if warranty == Product.Warranty.FULL_PERIOD and expires_at is None:
        raise ValidationError(
            gettext_lazy(
                "گارانتی این محصول تا پایان اشتراک است، پس تاریخ پایان اشتراک را وارد کنید."
            ),
            code="expires_on",
        )
    kept = tuple(
        DeliveryLine(line.title.strip(), line.value.strip())
        for line in lines
        if line.title.strip() or line.value.strip()
    )
    if not kept:
        raise ValidationError(gettext_lazy("دست‌کم یک سطر اطلاعات تحویل بنویسید."))
    if any(not line.title or not line.value for line in kept):
        raise ValidationError(gettext_lazy("در هر سطر، عنوان و مقدار را وارد کنید."))
    if (
        len(kept) > DELIVERY_LINES
        or len(note) > 2000
        or any(len(line.title) > 100 or len(line.value) > 2000 for line in kept)
    ):
        raise ValidationError(gettext_lazy("متن اطلاعات تحویل را کوتاه‌تر کنید."))
    if expires_at is not None and expires_at < timezone.localdate():
        raise ValidationError(gettext_lazy("تاریخ پایان اشتراک گذشته است."), code="expires_on")
    return DeliveryContent(kept, note.strip(), expires_at)


@transaction.atomic
def deliver_item(
    *,
    order_id: int,
    item_id: int,
    actor: User,
    expected_event_id: int,
    lines: Sequence[DeliveryLine],
    note: str,
    expires_at: date | None,
    actual_cost: Decimal,
) -> Delivery:
    item, account = _input_item(order_id=order_id, item_id=item_id, actor=actor, operator_only=True)
    content = delivery_content(lines, note, expires_at, item.product_snapshot.get("warranty"))
    _whole_toman(actual_cost, gettext_lazy("قیمت تأمین واقعی را درست وارد کنید."))
    _expect_page(
        item,
        expected_event_id,
        account,
        (OrderItem.Status.QUEUED, OrderItem.Status.DELIVERED),
        gettext_lazy(
            "این محصول قبلاً تحویل شده و اطلاعات این فرم ذخیره نشد. اطلاعات ثبت‌شده را با"
            " دکمه‌ی «نمایش اطلاعات تحویل» در صفحه‌ی سفارش ببینید."
        ),
    )
    # A stopped clock is a holiday's: the owner may still deliver during one.
    if (
        item.status != OrderItem.Status.QUEUED
        or item.paid_at is None
        or not holiday.clock_allows_delivery(item)
    ):
        raise ValidationError(
            gettext_lazy("الان نمی‌توانید برای این محصول اطلاعات تحویل ثبت کنید.")
        )
    item.status, item.delivered_at = OrderItem.Status.DELIVERED, timezone.now()
    item.expires_at, item.actual_cost = content.expires_at, actual_cost
    item.first_expires_on = content.expires_at
    item.warranty_ends_on = order_status.warranty_last_day(item)
    item.sla_paused_at = None
    item.save(
        update_fields=[
            "status",
            "delivered_at",
            "expires_at",
            "first_expires_on",
            "actual_cost",
            "warranty_ends_on",
            "sla_paused_at",
        ]
    )
    delivery = _write_set(item, account, OrderItem.Status.QUEUED, content)
    from apps.orders import operator_events

    operator_events.record_delivery_completed(
        item, delivery.event, actual_cost=actual_cost, is_replacement=False
    )
    return delivery


@transaction.atomic
def replace_delivery(
    *,
    order_id: int,
    item_id: int,
    actor: User,
    expected_event_id: int,
    lines: Sequence[DeliveryLine],
    note: str,
    expires_at: date | None,
    extra_cost: Decimal,
) -> Delivery:
    """A10a: a new current set; every earlier set stays, and delivered_at keeps the first."""
    item, account = _input_item(order_id=order_id, item_id=item_id, actor=actor, operator_only=True)
    content = delivery_content(lines, note, expires_at, item.product_snapshot.get("warranty"))
    invalid_cost = gettext_lazy("قیمت تأمین محصول جدید را درست وارد کنید.")
    _whole_toman(extra_cost, invalid_cost)
    _expect_page(
        item,
        expected_event_id,
        account,
        (OrderItem.Status.REPLACEMENT_REQUESTED, OrderItem.Status.DELIVERED),
        gettext_lazy(
            "این تعویض قبلاً ثبت شده و اطلاعات این فرم ذخیره نشد. اطلاعات ثبت‌شده را با"
            " دکمه‌ی «نمایش اطلاعات تحویل» در صفحه‌ی سفارش ببینید."
        ),
        with_set=True,
    )
    if item.status != OrderItem.Status.REPLACEMENT_REQUESTED:
        raise ValidationError(NO_OPEN_CLAIM)
    total = (item.actual_cost or Decimal(0)) + extra_cost
    if total > MAX_AMOUNT:
        raise ValidationError(invalid_cost)
    item.status, item.expires_at, item.actual_cost = (
        OrderItem.Status.DELIVERED,
        content.expires_at,
        total,
    )
    item.save(update_fields=["status", "expires_at", "actual_cost"])
    delivery = _write_set(item, account, OrderItem.Status.REPLACEMENT_REQUESTED, content)
    from apps.orders import operator_events

    operator_events.record_delivery_completed(
        item,
        delivery.event,
        actual_cost=item.actual_cost,
        extra_cost=extra_cost,
        is_replacement=True,
    )
    return delivery


@transaction.atomic
def open_claim(
    *, order_id: int, item_id: int, actor: User, expected_event_id: int, note: str, reason: str
) -> OrderItem:
    """A9, recorded by the operator after a customer reports a problem."""
    item, account = _input_item(order_id=order_id, item_id=item_id, actor=actor, operator_only=True)
    note = _event_note(note)
    _expect_page(
        item,
        expected_event_id,
        account,
        (OrderItem.Status.DELIVERED, OrderItem.Status.REPLACEMENT_REQUESTED),
        gettext_lazy("درخواست تعویض قبلاً ثبت شده و یادداشت این فرم ذخیره نشد."),
    )
    if item.status != OrderItem.Status.DELIVERED:
        raise ValidationError(gettext_lazy("درخواست تعویض فقط برای محصول تحویل‌شده ثبت می‌شود."))
    if reason not in operator_claim_reasons(item):
        raise ValidationError(gettext_lazy("یکی از دلیل‌ها را انتخاب کنید."))
    item.status = OrderItem.Status.REPLACEMENT_REQUESTED
    item.save(update_fields=["status"])
    _input_event(item, account, OrderItem.Status.DELIVERED, note, claim_reason=reason)
    return item


def operator_claim_reasons(item: OrderItem) -> list[str]:
    # The operator's note says what is wrong, so another problem is the buyer's choice only.
    reasons: list[str] = [OrderItemEvent.ClaimReason.DETAILS]
    if item.expires_at is not None:
        reasons.append(OrderItemEvent.ClaimReason.SUBSCRIPTION)
    if item.expires_at is not None or order_status.warranty_last_day(item) is not None:
        reasons.append(OrderItemEvent.ClaimReason.STOPPED)
    return reasons


def available_claim_reasons(
    item: OrderItem, *, current_delivery_at: datetime | None = None, now: datetime | None = None
) -> list[str]:
    if item.status != OrderItem.Status.DELIVERED:
        return []
    now = now or timezone.now()
    current_delivery_at = (
        current_delivery_at
        or item.deliveries.order_by("-pk").values_list("created_at", flat=True).first()
    )
    reasons: list[str] = []
    if current_delivery_at and now < current_delivery_at + timedelta(hours=48):
        reasons.append(OrderItemEvent.ClaimReason.DETAILS)
        if item.expires_at is not None:
            reasons.append(OrderItemEvent.ClaimReason.SUBSCRIPTION)
    end = order_status.warranty_last_day(item)
    if end is not None and timezone.localdate(now) <= end:
        reasons.append(OrderItemEvent.ClaimReason.STOPPED)
    # Another problem, in the buyer's words, within the same windows as the named ones.
    if reasons:
        reasons.append(OrderItemEvent.ClaimReason.OTHER)
    return reasons


CLAIM_DETAIL_LENGTH = 1000
# A Telegram username: letters, digits or underscores, five to 32 long, or four for a
# collectible one bought on Fragment.
TELEGRAM_HANDLE = re.compile(r"[A-Za-z0-9_]{4,32}")
# The private note of a rejection the operator left none on. Never an empty one: an answer
# without a note reads as a replacement (_refund_claim).
NO_PRIVATE_NOTE = "بدون یادداشت"


def _claim_words(detail: str) -> str:
    # A line break posts as two characters; the box and its limit count it as one.
    return detail.replace("\r\n", "\n").strip()


def _claim_handle(telegram: str) -> str:
    return telegram.strip().removeprefix("@")


@transaction.atomic
def open_customer_claim(
    *,
    order_id: int,
    item_id: int,
    actor: User,
    expected_event_id: int,
    reason: str,
    detail: str = "",
    telegram: str = "",
) -> OrderItem:
    account = User.objects.filter(pk=actor.pk, is_active=True).first()
    if account is None:
        raise PermissionDenied
    item = _locked_item(Order.objects.filter(pk=order_id, user_id=account.pk), item_id)
    if _input_replay(
        item,
        expected_event_id,
        OrderItem.Status.DELIVERED,
        OrderItem.Status.REPLACEMENT_REQUESTED,
        customer=True,
    ):
        latest = item.events.latest("pk")
        if latest.actor != OrderItemEvent.Actor.CUSTOMER or latest.actor_user_id != account.pk:
            raise ValidationError("وضعیت این خرید تغییر کرده است. صفحه را دوباره باز کنید.")
        # A second tab may hold other words; they are not stored, so they are never called sent.
        # Read for this comparison alone: nothing decrypted here leaves this function.
        kept = ClaimDetail.objects.filter(event=latest).first()
        same = (
            latest.claim_reason == reason
            and ((kept.text if kept else None) or "") == _claim_words(detail)
            and (kept.telegram if kept else "") == _claim_handle(telegram)
        )
        if not same:
            raise ValidationError(
                "برای این خرید قبلاً درخواست تعویض ثبت کرده‌اید و متن جدید ذخیره نشد."
                " اگر نکته‌ای مانده است، در تلگرام به پشتیبانی بگویید.",
                code="already_open",
            )
        return item
    if reason not in OrderItemEvent.ClaimReason.values:
        raise ValidationError(gettext_lazy("یکی از دلیل‌ها را انتخاب کنید."))
    if reason not in available_claim_reasons(item):
        raise ValidationError(gettext_lazy("مهلت ثبت درخواست با این دلیل تمام شده است."))
    words = _claim_words(detail)
    if reason == OrderItemEvent.ClaimReason.OTHER and not words:
        raise ValidationError(gettext_lazy("مشکل را در چند کلمه بنویسید."))
    if len(words) > CLAIM_DETAIL_LENGTH:
        raise ValidationError(gettext_lazy("تا ۱۰۰۰ کاراکتر می‌توانید بنویسید."))
    handle = _claim_handle(telegram)
    if handle and not TELEGRAM_HANDLE.fullmatch(handle):
        raise ValidationError(gettext_lazy("آیدی تلگرام را به شکل @username بنویسید."))
    item.status = OrderItem.Status.REPLACEMENT_REQUESTED
    item.save(update_fields=["status"])
    event = _input_event(
        item,
        account,
        OrderItem.Status.DELIVERED,
        customer=True,
        claim_reason=reason,
        notification="customer_claim",
    )
    if words or handle:
        ClaimDetail.objects.create(event=event, text=words or None, telegram=handle)
    from apps.orders import operator_events

    operator_events.record_customer_claim(item, event)
    return item


@transaction.atomic
def reject_claim(
    *,
    order_id: int,
    item_id: int,
    actor: User,
    expected_event_id: int,
    answer: str,
    note: str = "",
) -> OrderItem:
    """A10b: the current set stays current. `answer` is for the buyer, who reads it on the
    order page; `note` stays in the panel's history."""
    item, account = _input_item(order_id=order_id, item_id=item_id, actor=actor, operator_only=True)
    answer = _claim_words(answer)
    if not answer:
        raise ValidationError(
            gettext_lazy("برای مشتری بنویسید چرا درخواست را رد می‌کنید."), code="answer"
        )
    if len(answer) > CLAIM_DETAIL_LENGTH:
        raise ValidationError(
            gettext_lazy("پاسخ به مشتری تا ۱۰۰۰ کاراکتر می‌تواند باشد."), code="answer"
        )
    note = _event_note(note.strip() or NO_PRIVATE_NOTE)
    _expect_page(
        item,
        expected_event_id,
        account,
        (OrderItem.Status.REPLACEMENT_REQUESTED, OrderItem.Status.DELIVERED),
        gettext_lazy("رد درخواست تعویض قبلاً ثبت شده و متن این فرم ذخیره نشد."),
        with_set=False,
    )
    if item.status != OrderItem.Status.REPLACEMENT_REQUESTED:
        raise ValidationError(NO_OPEN_CLAIM)
    claim = item.events.filter(
        from_status=OrderItem.Status.DELIVERED, to_status=OrderItem.Status.REPLACEMENT_REQUESTED
    ).latest("pk")
    # A request the operator recorded for a buyer has no row of its own yet.
    ClaimDetail.objects.update_or_create(event=claim, defaults={"answer": answer})
    item.status = OrderItem.Status.DELIVERED
    item.save(update_fields=["status"])
    _input_event(
        item,
        account,
        OrderItem.Status.REPLACEMENT_REQUESTED,
        note,
        notification="replacement_rejected",
    )
    return item


def delayed_deadline(item: OrderItem, hours: int, at: datetime) -> datetime:
    """Where a delay of `hours` puts the deadline. The panel offers these times and the record
    reads them here too, so the operator gets the time they chose."""
    # A deadline already missed moves from now, or the customer is promised a time that has passed.
    return in_support_window(max(cast(datetime, item.due_at), at) + timedelta(hours=hours))


@transaction.atomic
def delay_supply(
    *,
    order_id: int,
    item_id: int,
    actor: User,
    expected_event_id: int,
    hours: int,
    note: str,
    at: datetime | None = None,
) -> OrderItem:
    """Moves a queued item's deadline later; the history row keeps its status. `at` is when the
    page that showed the new time was drawn."""
    item, account = _input_item(order_id=order_id, item_id=item_id, actor=actor, operator_only=True)
    note = _event_note(note)
    if type(hours) is not int or not 1 <= hours <= MAX_DELAY_HOURS:
        raise ValidationError(gettext_lazy("تأخیر را به ساعت بنویسید، از ۱ تا ۷۲."))
    _expect_page(
        item,
        expected_event_id,
        account,
        (OrderItem.Status.QUEUED, OrderItem.Status.QUEUED),
        gettext_lazy("تأخیر این محصول قبلاً ثبت شده است. مهلت جدید را در صفحه‌ی سفارش ببینید."),
    )
    if (
        item.status != OrderItem.Status.QUEUED
        or item.paid_at is None
        or item.due_at is None
        or item.sla_paused_at
    ):
        raise ValidationError(
            gettext_lazy("مهلت را فقط برای محصولی می‌توانید عوض کنید که در صف تحویل باشد.")
        )
    now = timezone.now()
    moved = delayed_deadline(item, hours, min(at or now, now))
    if moved <= now:
        raise ValidationError(
            gettext_lazy("این زمان گذشته است. زمان دیگری انتخاب کنید."), code="hours"
        )
    item.due_at = moved
    item.save(update_fields=["due_at"])
    due = timezone.localtime(item.due_at)
    when = f"{format_jalali(due)}، {to_persian_digits(due.strftime('%H:%M'))}"
    _input_event(
        item,
        account,
        OrderItem.Status.QUEUED,
        f"{note} · مهلت جدید: {when}",
        notification="supply_delayed",
    )
    return item


# The shop refunds only what it cannot supply; nothing voluntary is cancelled after payment.
PAID_CANCELLATIONS: dict[str, tuple[str, ...]] = {
    OrderItem.CancelReason.SUPPLY_FAILURE: (
        OrderItem.Status.QUEUED,
        OrderItem.Status.AWAITING_INPUT,
    ),
    OrderItem.CancelReason.INPUT_TIMEOUT: (OrderItem.Status.AWAITING_INPUT,),
    OrderItem.CancelReason.WARRANTY_REFUND: (OrderItem.Status.REPLACEMENT_REQUESTED,),
}
INPUT_TIMEOUT_DAYS = 21
INPUT_FINAL_DAYS = 7  # between the final warning and the cancellation


def input_timeout_day(item: OrderItem, today: date | None = None) -> date:
    """The Tehran day from which this waiting episode ends in cancellation (ADR-0009).

    The 21st day after the request, or later when the final warning goes out late: it
    always leaves its full days. Until it goes, that is counted as if it went today.
    """
    day = timezone.localdate(item.input_requested_at) + timedelta(days=INPUT_TIMEOUT_DAYS)
    if item.input_notice >= OrderItem.InputNotice.FINAL:
        return item.input_cancel_on or day  # a release before the column stored no day
    return max(day, (today or timezone.localdate()) + timedelta(days=INPUT_FINAL_DAYS))


def input_last_day(item: OrderItem, today: date | None = None) -> datetime:
    # The notices name the last whole day to send; cancellation starts the day after.
    return datetime.combine(input_timeout_day(item, today), time.min, TEHRAN) - timedelta(minutes=1)


def _refund_claim(item: OrderItem) -> tuple[OrderItemEvent, bool]:
    """Find the originating claim and whether the first delivery's failure was never fixed."""
    claims = item.events.filter(
        from_status=OrderItem.Status.DELIVERED, to_status=OrderItem.Status.REPLACEMENT_REQUESTED
    ).only("claim_reason", "created_at")
    claim = claims.order_by("-pk").first()
    # The replacement event has no note. A rejection requires one, even after purge.
    deliveries = item.events.filter(
        from_status__in=(OrderItem.Status.QUEUED, OrderItem.Status.REPLACEMENT_REQUESTED),
        to_status=OrderItem.Status.DELIVERED,
        note="",
    )
    while claim is not None:
        delivery = (
            deliveries.filter(pk__lt=claim.pk)
            .order_by("-pk")
            .values_list("pk", "from_status", "created_at")
            .first()
        )
        # Another problem, reported within the 48 hours a delivery problem has, counts as one.
        failed = claim.claim_reason in (
            OrderItemEvent.ClaimReason.DETAILS,
            OrderItemEvent.ClaimReason.SUBSCRIPTION,
        ) or (
            claim.claim_reason == OrderItemEvent.ClaimReason.OTHER
            and delivery is not None
            and claim.created_at <= delivery[2] + timedelta(hours=48)
        )
        if not failed:
            return claim, False
        if delivery is None:
            break
        delivery_id, before, _ = delivery
        if before == OrderItem.Status.QUEUED:
            return claim, True
        claim = claims.filter(pk__lt=delivery_id).order_by("-pk").first()
    raise ValidationError(NO_OPEN_CLAIM)


def refund_amount(item: OrderItem, reason: str, today: date | None = None) -> Decimal:
    """What cancelling this paid item for this reason owes; the page and the service share it.

    A first-delivery failure that was never fixed owes the paid amount. An ordinary warranty
    refund owes the share of the warranty's days left on the day of the claim that led to it,
    that day included.
    """
    if item.paid_at is None or item.status not in PAID_CANCELLATIONS.get(reason, ()):
        raise ValidationError(gettext_lazy("این محصول را نمی‌توانید با این دلیل لغو کنید."))
    today = today or timezone.localdate()
    if reason == OrderItem.CancelReason.INPUT_TIMEOUT and today < input_timeout_day(item, today):
        raise ValidationError(
            gettext_lazy(
                "مشتری تا پایان %(day)s برای فرستادن اطلاعات فرصت دارد. بعد از آن می‌توانید"
                " خرید را با این دلیل لغو کنید."
            ),
            params={"day": panel_jalali(input_last_day(item, today))},
        )
    if reason != OrderItem.CancelReason.WARRANTY_REFUND:
        return item.paid_amount
    claim, never_worked = _refund_claim(item)
    if never_worked:
        return item.paid_amount
    delivered = timezone.localdate(cast(datetime, item.delivered_at))
    claimed = timezone.localdate(claim.created_at)
    warranty_end, expiry = order_status.warranty_last_day(item), item.first_expires_on
    if (
        warranty_end is None
        or not delivered <= claimed <= warranty_end
        or (expiry is not None and claimed > expiry)
    ):
        raise ValidationError(
            gettext_lazy("این درخواست پس از پایان گارانتی ثبت شده است. درخواست را رد کنید.")
        )
    start = order_status.period_first_day(item, delivered)
    days = (warranty_end - start).days + 1
    left = days - max(0, (claimed - start).days)
    # Whole toman, half up, like a percentage discount.
    return (item.paid_amount * left * 2 + days) // (days * 2)


@transaction.atomic
def cancel_paid_item(
    *, order_id: int, item_id: int, actor: User, expected_event_id: int, reason: str, note: str
) -> OrderItem:
    """A6, A8 and A11: the cancellation, the refund it owes and the code's return, together."""
    note = _event_note(note)
    plans: dict[int, Plan] = {}
    item, account = _input_item(
        order_id=order_id,
        item_id=item_id,
        actor=actor,
        operator_only=True,
        perms=["payments.add_refund"],
        then=lambda order: _lock_money(order, item_id, plans),
    )
    latest = item.events.latest("pk")
    _expect_page(
        item,
        expected_event_id,
        account,
        # A repeat finds its own cancellation as the latest row, from whatever status it left.
        (latest.from_status or "", OrderItem.Status.CANCELLED),
        gettext_lazy("لغو این محصول قبلاً ثبت شده است. جزئیات را در صفحه‌ی سفارش ببینید."),
    )
    return _cancel_paid(item, account, plans, reason, note)


def _lock_money(order: Order, item_id: int, plans: dict[int, Plan]) -> None:
    # Payment, plan and code sit between order and item in the shared lock order.
    Payment.objects.select_for_update().filter(order=order, status=Payment.Status.VERIFIED).first()
    plan_ids = list(order.items.filter(pk=item_id).values_list("plan_id", flat=True))
    plans.update(_plans(plan_ids, lock=True))
    if order.discount_code_id is not None:
        DiscountCode.objects.select_for_update().filter(pk=order.discount_code_id).first()


def _cancel_paid(
    item: OrderItem,
    account: User | None,
    plans: dict[int, Plan],
    reason: str,
    note: str,
    today: date | None = None,
) -> OrderItem:
    """The locked half of a paid cancellation; no account means the system's 21-day end."""
    order_id = item.order_id
    amount = refund_amount(item, reason, today)
    paid = (
        Payment.objects.filter(order_id=order_id, status=Payment.Status.VERIFIED)
        .values_list("amount", flat=True)
        .first()
    )
    owed = Refund.objects.filter(order_item__order_id=order_id).aggregate(total=Sum("amount"))
    if paid is None or (owed["total"] or 0) + amount > paid:
        raise ValidationError(
            gettext_lazy("با این لغو، بازپرداخت‌های سفارش از پولی که مشتری داده بیشتر می‌شود.")
        )
    before = item.status
    item.status, item.cancel_reason = OrderItem.Status.CANCELLED, reason
    item.save(update_fields=["status", "cancel_reason"])
    event = _input_event(item, account, before, note, notification="item_cancelled")
    if amount:
        Refund.objects.create(order_item=item, amount=amount, created_by=account)
    from apps.orders import operator_events

    operator_events.record_item_cancelled(item, event)
    plan = plans[item.plan_id]
    if (
        reason == OrderItem.CancelReason.INPUT_TIMEOUT
        and item.stock_debited
        and plan.stock_quantity is not None
    ):
        if plan.stock_quantity >= 2147483647:
            raise ValidationError(gettext_lazy("موجودی این پلن را بررسی کنید."))
        Plan.objects.filter(pk=plan.pk).update(stock_quantity=plan.stock_quantity + 1)
    order = Order.objects.get(pk=order_id)
    if order.discount_code_id is not None:
        items = list(order.items.defer("customer_input"))
        covered = [each for each in items if each.discount_share > 0] or items
        if all(
            each.delivered_at is None
            and each.status in (OrderItem.Status.CANCELLED, OrderItem.Status.REFUNDED)
            for each in covered
        ):
            _release_redemption(
                order, DiscountCode.objects.get(pk=order.discount_code_id), timezone.now()
            )
    return item


def mark_item_refunded(*, item: OrderItem, refund: Refund, actor: User) -> OrderItemEvent:
    """A12; execute_refunds holds the order, item and refund locks."""
    if (
        item.status != OrderItem.Status.CANCELLED
        or refund.order_item_id != item.pk
        or refund.status != Refund.Status.EXECUTED
    ):
        raise ValidationError(gettext_lazy("این محصول بازپرداخت واریزشده ندارد."))
    item.status = OrderItem.Status.REFUNDED
    item.save(update_fields=["status"])
    return _input_event(item, actor, OrderItem.Status.CANCELLED, notification="item_refunded")


def mark_item_owed_again(*, item: OrderItem, actor: User) -> OrderItemEvent:
    """A15, A12 taken back; return_transfer holds the order, item and refund locks."""
    if item.status != OrderItem.Status.REFUNDED:
        raise ValidationError(gettext_lazy("این محصول بازپرداخت واریزشده ندارد."))
    item.status = OrderItem.Status.CANCELLED
    item.save(update_fields=["status"])
    return _input_event(item, actor, OrderItem.Status.REFUNDED)


NO_OPEN_CLAIM = gettext_lazy("برای این محصول درخواست تعویضی باز نیست.")
MAX_DELAY_HOURS = 72


def _whole_toman(amount: Decimal, message: Any) -> None:
    if not (
        isinstance(amount, Decimal)
        and amount.is_finite()
        and amount == amount.to_integral_value()
        and 0 <= amount <= MAX_AMOUNT
    ):
        raise ValidationError(message)


def _event_note(note: str) -> str:
    note = note.strip()
    if not note:
        raise ValidationError(gettext_lazy("یادداشت را بنویسید."))
    if len(note) > 2000:
        raise ValidationError(gettext_lazy("متن یادداشت را کوتاه‌تر کنید."))
    return note


def _expect_page(
    item: OrderItem,
    expected_event_id: int,
    account: User,
    done: tuple[str, str],
    repeated: Any,
    *,
    with_set: bool | None = None,
) -> None:
    """Refuse a page opened before the item's latest change."""
    latest = item.events.order_by("-pk").first()
    if latest is not None and latest.pk == expected_event_id:
        return
    # This operator submitted the same page twice (a double click or a second tab): the
    # first submission stands, and this one is not stored, so it is never reported as success.
    if (
        latest is not None
        and (latest.from_status, latest.to_status, latest.actor_user_id) == (*done, account.pk)
        and (with_set is None or hasattr(latest, "delivery") == with_set)
    ):
        previous = item.events.filter(pk__lt=latest.pk).order_by("-pk").first()
        if previous is not None and previous.pk == expected_event_id:
            raise ValidationError(repeated)
    raise ValidationError(ITEM_MOVED)


RETENTION_DAYS = 30
# How long after its end a subscription can be renewed; never longer than RETENTION_DAYS,
# because the operator renews with the login of the ended one.
RENEWAL_DAYS = 30


def retention_deadline(
    *,
    delivered_at: datetime,
    expires_at: date | None,
    warranty: str | None,
    warranty_ends_on: date | None = None,
    latest_set_at: datetime | None = None,
) -> date:
    """ADR-0007: the later of the subscription's end and the warranty's end, then 30 days.

    A set delivered later, such as a replacement after the warranty, is kept 30 days too.
    """
    delivered = timezone.localdate(delivered_at)
    warranty_end = delivered + timedelta(days=Product.Warranty.fixed_days(warranty))
    # A replacement may end sooner than what was sold, and the warranty then outlives expires_at.
    end = max(expires_at or delivered, warranty_end, warranty_ends_on or delivered)
    if latest_set_at is not None:
        end = max(end, timezone.localdate(latest_set_at))
    return end + timedelta(days=RETENTION_DAYS)


def details_deadline(item: OrderItem, latest_set_at: datetime | None = None) -> date | None:
    """The day a delivered item's details are deleted; None while a claim is open, since the
    operator judges it against the current set."""
    if item.delivered_at is None or item.status == OrderItem.Status.REPLACEMENT_REQUESTED:
        return None
    return retention_deadline(
        delivered_at=item.delivered_at,
        expires_at=item.expires_at,
        warranty=item.product_snapshot.get("warranty"),
        warranty_ends_on=item.warranty_ends_on,
        latest_set_at=latest_set_at
        or Delivery.objects.filter(order_item_id=item.pk)
        .order_by("-pk")
        .values_list("created_at", flat=True)
        .first(),
    )


def kept_until(item: OrderItem, latest_set_at: datetime | None = None) -> date | None:
    """The last whole day the buyer finds the delivered details here, while one is certain."""
    due = details_deadline(item, latest_set_at)
    return due - timedelta(days=1) if due and due > timezone.localdate() else None


def _details_due(item: OrderItem, today: date) -> bool:
    if item.delivered_at is not None:
        due = details_deadline(item)
        if due is None or due > today:
            return False
        # A renewal continues this login, so it stays until the renewal is delivered or ends.
        return not item.renewals.filter(
            status__in=[
                OrderItem.Status.PENDING_PAYMENT,
                OrderItem.Status.QUEUED,
                OrderItem.Status.AWAITING_INPUT,
            ]
        ).exists()
    if item.status not in (OrderItem.Status.CANCELLED, OrderItem.Status.REFUNDED):
        return False
    moved = (
        item.events.filter(to_status=OrderItem.Status.CANCELLED)
        # A refund the bank sent back ends nothing anew.
        .exclude(from_status=OrderItem.Status.REFUNDED)
        .order_by("-pk")
        .values_list("created_at", "order_item__order__cancelled_at")
        .first()
    )
    # An undone payment closes an order again as of the day it was first closed.
    return (
        moved is not None
        and timezone.localdate(min(filter(None, moved))) + timedelta(days=RETENTION_DAYS) <= today
    )


def delete_expired_details(today: date | None = None) -> int:
    """Deletes every delivered set and customer input past its ADR-0007 deadline.

    Only what still holds details is selected, so a rerun, or a day caught up late,
    deletes nothing twice.
    """
    today = today or timezone.localdate()
    candidates = (
        OrderItem.objects.annotate(input_length=Length(Cast("customer_input", TextField())))
        .filter(
            Q(Exists(Delivery.objects.filter(order_item_id=OuterRef("pk"))))
            | Q(Exists(ClaimDetail.objects.filter(event__order_item_id=OuterRef("pk"))))
            | Q(input_length__gt=0)
            | ~Q(input_question="")
        )
        .filter(
            Q(delivered_at__isnull=False)
            | Q(status__in=[OrderItem.Status.CANCELLED, OrderItem.Status.REFUNDED])
        )
        .defer("customer_input")
    )
    deleted = 0
    for item in candidates.iterator(chunk_size=500):
        try:
            if _details_due(item, today):
                deleted += _forget(item.pk, today)
        except Exception as error:  # one item must not keep every later item's details
            logger.error("Retention deletion failed for item %s: %s", item.pk, type(error).__name__)
    return deleted


@transaction.atomic
def _forget(item_id: int, today: date) -> int:
    item = OrderItem.objects.select_for_update().defer("customer_input").get(pk=item_id)
    if not _details_due(item, today):
        return 0
    removed = []
    # Deleted without loading a row, so no value is decrypted and an unreadable one still goes.
    sets = Delivery.objects.filter(order_item=item).only("pk")
    if sets.exists():
        DeliveryField.objects.filter(delivery__order_item=item).delete()
        sets.delete()
        removed.append("اطلاعات تحویل")
    held = OrderItem.objects.filter(pk=item.pk)
    if held.annotate(n=Length(Cast("customer_input", TextField()))).filter(n__gt=0).exists():
        held.update(customer_input="")
        removed.append("اطلاعات فعال‌سازی")
    # A request the operator records late is answered late: its answer has days of its own.
    added = ClaimDetail.objects.filter(
        event__order_item=item,
        event__created_at__date__lte=today - timedelta(days=RETENTION_DAYS),
    )
    if added.filter(text__isnull=False).exists():
        removed.append("توضیح مشتری")
    if added.exclude(telegram="").exists():
        removed.append("آیدی تلگرام مشتری")
    if added.filter(answer__isnull=False).exists():
        removed.append("پاسخ درخواست تعویض")
    added.delete()
    if held.exclude(input_question="").update(input_question=""):
        removed.append("پیام به مشتری")
    if not removed:
        return 0
    named = removed[0] if len(removed) == 1 else "، ".join(removed[:-1]) + " و " + removed[-1]
    OrderItemEvent.objects.create(
        order_item=item,
        from_status=item.status,
        to_status=item.status,
        actor=OrderItemEvent.Actor.SYSTEM,
        note=named + " بعد از پایان مهلت نگهداری حذف شد.",
    )
    return 1


def _write_set(item: OrderItem, account: User, before: str, content: DeliveryContent) -> Delivery:
    delivery = Delivery.objects.create(
        order_item=item,
        event=_input_event(item, account, before, notification="delivery_completed"),
        note=content.note,
    )
    DeliveryField.objects.bulk_create(
        DeliveryField(delivery=delivery, position=n, title=line.title, value=line.value)
        for n, line in enumerate(content.lines)
    )
    return delivery


def reveal_delivery(
    *,
    order_id: int,
    item_id: int,
    actor: User,
    ip: str | None,
    customer_session: str | None = None,
) -> DeliveryContent | None:
    """The current set, decrypted only after its access row is written; None before delivery."""
    with transaction.atomic(durable=True):
        if customer_session is None:
            _may_reveal(actor)
            item = _locked_item(Order.objects.filter(pk=order_id), item_id)
        else:
            from apps.orders import proof

            order, _ = proof.locked_order(order_id, actor)
            if not proof.is_confirmed(order=order, session_key=customer_session):
                raise PermissionDenied
            item = _locked_item(Order.objects.filter(pk=order.pk, user_id=actor.pk), item_id)
            if item.status not in (
                OrderItem.Status.DELIVERED,
                OrderItem.Status.REPLACEMENT_REQUESTED,
            ):
                return None
        current = (
            Delivery.objects.filter(order_item_id=item.pk)
            .order_by("-pk")
            .values_list("pk", flat=True)
            .first()
        )
        if current is None:
            return None
        _log_reveal(
            item.pk,
            actor,
            ip,
            CredentialAccessLog.Target.DELIVERY,
            "customer" if customer_session is not None else "panel",
        )
        delivery = Delivery.objects.get(pk=current)
        content = DeliveryContent(
            tuple(DeliveryLine(row.title, row.value) for row in delivery.fields.all()),
            delivery.note,
            item.expires_at,
        )
    return content


@dataclass(frozen=True)
class OrderLine:
    plan: Plan
    quantity: int
    customer_input: str | None = field(default=None, repr=False)
    renews_id: int | None = None


@dataclass(frozen=True)
class PricedLine:
    plan: Plan
    quantity: int
    customer_input: str = field(repr=False)
    price: Decimal
    snapshot: dict[str, Any]
    renews_id: int | None = None

    @property
    def amount(self) -> Decimal:
        return self.price * self.quantity

    @property
    def warranty_label(self) -> str:
        return order_status.warranty_label(self.snapshot, renewal=self.renews_id is not None)


@dataclass(frozen=True)
class Purchase:
    lines: tuple[PricedLine, ...]
    subtotal: Decimal
    code: DiscountCode | None
    discount: Decimal
    discount_snapshot: dict[str, Any]
    policy_snapshot: dict[str, Any]

    @property
    def total(self) -> Decimal:
        return self.subtotal - self.discount

    def terms(self) -> dict[str, Any]:
        return {
            "lines": [
                {
                    "plan": line.plan.pk,
                    "quantity": line.quantity,
                    "price": str(line.price),
                    "facts": line.snapshot,
                    "max_quantity": line.plan.max_quantity,
                }
                for line in self.lines
            ],
            "subtotal": str(self.subtotal),
            "discount": str(self.discount),
            "discount_terms": self.discount_snapshot,
            "policies": self.policy_snapshot,
            "total": str(self.total),
        }

    def terms_digest(self) -> str:
        return hashlib.sha256(
            json.dumps(
                self.terms(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        ).hexdigest()


class UnpaidOrderExists(ValidationError):
    def __init__(self, order: Order) -> None:
        self.order = order
        super().__init__("اول سفارش فعلی را پرداخت یا لغو کنید.")


# Counted over the last 24 hours, cancelled orders included: each one sends its messages.
ORDERS_PER_DAY = 10


def check_order_limit(account: User) -> None:
    placed = Order.objects.filter(user_id=account.pk).order_by("-created_at")
    earliest = placed.values_list("created_at", flat=True)[ORDERS_PER_DAY - 1 : ORDERS_PER_DAY]
    again = earliest[0] + timedelta(hours=24) if earliest else None
    if again is None or again <= timezone.now():
        return
    # Up to the next whole minute, so the time shown is never early.
    shown = timezone.localtime(again) + timedelta(minutes=1, microseconds=-1)
    raise ValidationError(
        f"در هر ۲۴ ساعت تا {to_persian_digits(ORDERS_PER_DAY)} سفارش می‌توانید ثبت کنید و"
        f" سفارش‌های لغوشده هم حساب می‌شوند. از {format_jalali(shown)}، ساعت"
        f" {to_persian_digits(shown.strftime('%H:%M'))} دوباره می‌توانید سفارش ثبت کنید.",
        code="order_limit",
    )


def _money(value: Decimal) -> Decimal:
    if (
        not value.is_finite()
        or value < 0
        or value > MAX_AMOUNT
        or value != value.to_integral_value()
    ):
        raise ValidationError("مبلغ این سفارش از حد مجاز بیشتر است.")
    return value


def _snapshot(plan: Plan) -> dict[str, Any]:
    product, terms = plan.product, plan.terms
    return {
        "name": product.name,
        "plan_title": plan.title,
        "category_id": product.category_id,
        "category_name": product.category.name,
        "warranty": terms.warranty,
        "delivery_type": terms.delivery_type,
        "delivery_hours": terms.delivery_hours,
        "delivery_note": terms.delivery_note,
        "duration_days": plan.duration_days,
        "usage_notes": terms.usage_notes_shown,
        "refund_note": terms.refund_note,
        "important_note": terms.important_note,
        "requires_customer_input": plan.requires_customer_input,
        "input_type": plan.input_type,
        "telegram_required": plan.telegram_required,
        "customer_input_label": plan.activation_input_label,
        "specs": [{"title": spec.title, "value": spec.value} for spec in product.specs.all()],
        "full_description": product.full_description,
        "sections": [
            {
                "kind": section.kind,
                "title": section.title
                or (
                    ""
                    if section.kind == ProductSection.Kind.FREE
                    else str(section.get_kind_display())
                ),
                "body": section.body,
            }
            for section in product.sections.all()
        ],
    }


def _policy_snapshot() -> dict[str, Any]:
    pages = Page.objects.filter(
        slug__in=[Page.Slug.TERMS, Page.Slug.REFUNDS, Page.Slug.CONTACT], is_published=True
    ).values("slug", "title", "body")
    snapshot = {}
    for page in pages:
        body = page["body"]
        if page["slug"] == Page.Slug.CONTACT:
            body = f"{body}\n\n{_support_channels()}".lstrip()
        facts = {"title": page["title"], "body": body}
        content = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        snapshot[page["slug"]] = {
            **facts,
            "content_hash": hashlib.sha256(content.encode()).hexdigest(),
        }
    return snapshot


def _support_channels() -> str:
    """The section templates/cms/page.html prints under the contact page, as Markdown,
    so the saved page holds the channels the buyer was shown, not only the text."""
    channels = support.details()
    lines = [
        "## راه‌های ارتباط با پشتیبانی",
        f"{channels['hours']} به وقت تهران",
        f"[تلگرام: {channels['telegram']}]({channels['telegram_url']})",
    ]
    if channels["email"]:
        lines.append(f"[ایمیل: {channels['email']}](mailto:{channels['email']})")
    return "\n\n".join(lines)


def _code_name(value: str) -> str:
    if not isinstance(value, str) or len(value) > 32:
        raise ValidationError("این کد تخفیف درست نیست.")
    value = normalize_digits(value).upper()
    if value and not re.fullmatch(r"[A-Z0-9]{4,8}", value):
        raise ValidationError("این کد تخفیف درست نیست.")
    return value


def refuse_ended_code(code: DiscountCode, user_id: int, at: datetime) -> None:
    if not code.is_active:
        raise ValidationError("این کد تخفیف غیرفعال است.")
    if code.valid_from and at < code.valid_from:
        raise ValidationError("اعتبار این کد تخفیف هنوز شروع نشده است.")
    if code.valid_until and at >= code.valid_until:
        raise ValidationError("مهلت استفاده از این کد تخفیف تمام شده است.")
    if code.max_uses is not None and code.used_count >= code.max_uses:
        raise ValidationError("ظرفیت این کد تخفیف تمام شده است.")
    uses = DiscountRedemption.objects.filter(
        discount_code=code, user_id=user_id, released_at__isnull=True
    )
    if code.per_user_limit is not None and uses.count() >= code.per_user_limit:
        raise ValidationError("از این کد تخفیف قبلاً استفاده کرده‌اید.")


def _discount(
    code: DiscountCode | None, user_id: int, lines: Sequence[PricedLine], at: datetime
) -> tuple[Decimal, dict[str, Any]]:
    if code is None:
        return Decimal(0), {}
    refuse_ended_code(code, user_id, at)
    subtotal = sum((line.price * line.quantity for line in lines), Decimal(0))
    if code.min_order_amount is not None and subtotal < code.min_order_amount:
        raise ValidationError("برای استفاده از این کد تخفیف، مبلغ سفارش باید بیشتر باشد.")
    product_ids = (
        sorted(code.products.values_list("pk", flat=True))
        if code.scope == DiscountCode.Scope.SELECTED
        else []
    )
    eligible = sum(
        (
            line.price * line.quantity
            for line in lines
            if code.scope == DiscountCode.Scope.ALL or line.plan.product_id in product_ids
        ),
        Decimal(0),
    )
    if eligible <= 0:
        raise ValidationError("این کد تخفیف شامل این سفارش نمی‌شود.")
    amount = (
        (eligible * code.value / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        if code.kind == DiscountCode.Kind.PERCENT
        else code.value
    )
    return min(amount, eligible), {
        "code": code.code,
        "kind": code.kind,
        "value": str(code.value),
        "scope": code.scope,
        "products": product_ids,
        "minimum": str(code.min_order_amount) if code.min_order_amount is not None else None,
    }


def discount_shares(prices: dict[int, Decimal], discount: Decimal) -> dict[int, Decimal]:
    """An order's discount over the items its code covered, keyed by item ID.

    In proportion to price, rounded down, and each toman left over goes to the lowest IDs
    among the items that cost something, so the shares add up to the discount exactly, no
    share passes its price and the same order always splits alike.
    """
    total = sum(prices.values(), Decimal(0))
    if discount <= 0 or total <= 0:
        return dict.fromkeys(prices, Decimal(0))
    shares = {pk: price * discount // total for pk, price in prices.items()}
    payable = sorted(pk for pk, price in prices.items() if price > 0)
    for pk in payable[: int(discount - sum(shares.values()))]:
        shares[pk] += 1
    return shares


def _price(
    *,
    user_id: int,
    lines: Sequence[OrderLine],
    plans: dict[int, Plan],
    code: DiscountCode | None,
    at: datetime,
) -> Purchase:
    if not lines or len(lines) > 100:
        raise ValidationError("اطلاعات سفارش درست نیست.")
    ids = [line.plan.pk for line in lines]
    if len(set(ids)) != len(ids):
        raise ValidationError("سبد خرید را دوباره باز کنید و ثبت سفارش را ادامه دهید.")
    prepared = []
    subtotal = Decimal(0)
    for line in sorted(lines, key=lambda line: line.plan.pk or 0):
        plan = plans.get(line.plan.pk or 0)
        if plan is None or not plan.is_available or not plan.product.is_public:
            raise ValidationError("این سرویس فعلاً موجود نیست.")
        plan.validate_input_configuration()
        if type(line.quantity) is not int or not 1 <= line.quantity <= plan.max_quantity:
            raise ValidationError("تعداد انتخابی را در سبد خرید اصلاح کنید.")
        if plan.stock_left == 0:
            raise ValidationError(
                "«%(plan)s» فعلاً موجود نیست. برای ادامه‌ی خرید، آن را از سبد خرید حذف کنید.",
                params={"plan": plan.name_in_shop},
            )
        if plan.stock_left is not None and plan.stock_left < line.quantity:
            raise ValidationError(
                "تعداد انتخابی بیشتر از موجودی است. تعداد را در سبد خرید کمتر کنید."
            )
        value = "" if line.customer_input is None else line.customer_input
        if not isinstance(value, str) or len(value) > 2000:
            raise ValidationError("اطلاعات فعال‌سازی درست نیست.")
        price = _money(effective_price(plan, at=at))
        _money(plan.cost_price)
        subtotal = _money(subtotal + price * line.quantity)
        prepared.append(
            PricedLine(plan, line.quantity, value.strip(), price, _snapshot(plan), line.renews_id)
        )
    discount, snapshot = _discount(code, user_id, prepared, at)
    purchase = Purchase(
        tuple(prepared), subtotal, code, _money(discount), snapshot, _policy_snapshot()
    )
    if purchase.total == 0:
        raise ValidationError("سفارش با مبلغ نهایی صفر ثبت نمی‌شود.")
    return purchase


def _plans(ids: Sequence[int], *, lock: bool) -> dict[int, Plan]:
    queryset = Plan.objects.filter(pk__in=ids)
    product_ids = sorted(set(queryset.values_list("product_id", flat=True)))
    if lock:
        list(Product.objects.select_for_update().filter(pk__in=product_ids).order_by("pk"))
        queryset = queryset.select_for_update(of=("self",))
    plans = list(
        queryset.select_related("product", "product__category")
        .prefetch_related("product__specs", "product__sections")
        .order_by("pk")
    )
    if any(plan.product_id not in product_ids for plan in plans):
        raise ValidationError(
            "مشخصات این سرویس تغییر کرده است. صفحه را دوباره باز کنید تا اطلاعات جدید را ببینید."
        )
    return {plan.pk: plan for plan in plans}


def quote_order(*, user: User, lines: Sequence[OrderLine], discount_code: str = "") -> Purchase:
    name = _code_name(discount_code)
    code = DiscountCode.objects.filter(code=name).first() if name else None
    if name and code is None:
        raise ValidationError("این کد تخفیف درست نیست.")
    purchase = _price(
        user_id=user.pk,
        lines=lines,
        plans=_plans([line.plan.pk for line in lines], lock=False),
        code=code,
        at=timezone.now(),
    )
    _check_renewals(user, lines, lock=False)
    return purchase


CHECKOUT_EMAIL_REQUIRED = "ایمیل Gmail خود را وارد کنید."
RENEWAL_CLOSED = "این اشتراک فعلاً تمدید نمی‌شود."
RENEWAL_OVER = "مهلت تمدید این اشتراک تمام شده است. برای ادامه، اشتراک جدید بخرید."


# `Plan.is_renewable` as a condition on order items.
RENEWABLE = Q(plan__renewable=True) | Q(plan__renewable=None, plan__product__renewable=True)


def renewed_items() -> QuerySet[OrderItem]:
    """Items a standing purchase already renews: the next renewal extends that newer item,
    so the old one would only count the same days twice."""
    ended = [OrderItem.Status.CANCELLED, OrderItem.Status.REFUNDED]
    return OrderItem.objects.filter(renewals__in=OrderItem.objects.exclude(status__in=ended))


def renewal_last_day(item: OrderItem) -> date | None:
    """The last day a subscription can be renewed; None for one with no end date."""
    return item.expires_at + timedelta(days=RENEWAL_DAYS - 1) if item.expires_at else None


def renewal_refusal(item: OrderItem) -> str:
    """Why this item cannot be renewed, or nothing. Stock is the plan's own question."""
    # A list of items carries both answers (selectors.customer_orders) instead of asking per item.
    renewed, kept = getattr(item, "renewed", None), getattr(item, "kept_sets", None)
    if (
        item.status != OrderItem.Status.DELIVERED
        or not item.plan.is_renewable
        or (renewed_items().filter(pk=item.pk).exists() if renewed is None else renewed)
    ):
        return RENEWAL_CLOSED
    last_day = renewal_last_day(item)
    if last_day is not None:
        return RENEWAL_OVER if timezone.localdate() > last_day else ""
    # With no end to count from, for as long as the login to renew is still here.
    return "" if (item.deliveries.exists() if kept is None else kept) else RENEWAL_OVER


def _check_renewals(account: User, lines: Sequence[OrderLine], *, lock: bool) -> None:
    """A cart row is the buyer's word: each renewal must name one delivered, renewable item
    of this buyer's, on the same plan."""
    renewing = [line for line in lines if line.renews_id is not None]
    if not renewing:
        return
    items = OrderItem.objects.select_related("plan__product").defer("customer_input")
    if lock:
        # The nightly deletion locks the same row: it sees this renewal, or this sees it gone.
        items = items.select_for_update(of=("self",))
    own = {
        item.pk: item
        for item in items.filter(
            pk__in=[line.renews_id for line in renewing], order__user=account
        ).order_by("pk")
    }
    for line in renewing:
        item = own.get(line.renews_id or 0)
        if item is None or line.quantity != 1 or item.plan_id != line.plan.pk:
            raise ValidationError(RENEWAL_CLOSED)
        if refusal := renewal_refusal(item):
            raise ValidationError(refusal)


def checkout_email_required(account: User) -> bool:
    return not (account.email or (account.telegram_id and account.telegram_linked_at))


def replay_checkout(*, user: User, checkout_id: uuid.UUID, submission_digest: str) -> Order | None:
    order = Order.objects.filter(checkout_id=checkout_id).first()
    if order is not None and (
        order.user_id != user.pk
        or not constant_time_compare(order.submission_digest, submission_digest)
    ):
        raise ValidationError(
            "این فرم قبلاً با اطلاعات دیگری فرستاده شده است. صفحه را دوباره باز کنید."
        )
    return order


@transaction.atomic
def place_order(
    *,
    user: User,
    lines: Sequence[OrderLine],
    email: str = "",
    channel: str = Order.Channel.WEB,
    discount_code: str = "",
    checkout_id: uuid.UUID | None = None,
    submission_digest: str = "",
    expected_terms: dict[str, Any] | str | None = None,
    save_email: bool = False,
) -> Order:
    account = (
        User.objects.select_for_update(no_key=True).filter(pk=user.pk, is_active=True).first()
        if user.pk
        else None
    )
    if account is None:
        raise PermissionDenied
    if checkout_id is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", submission_digest):
            raise ValidationError("اطلاعات ثبت سفارش درست نیست.")
        if replay := replay_checkout(
            user=account, checkout_id=checkout_id, submission_digest=submission_digest
        ):
            return replay
    if (
        channel not in (Order.Channel.WEB, Order.Channel.BOT)
        or not lines
        or len(lines) > 100
        or any(type(line.plan.pk) is not int for line in lines)
    ):
        raise ValidationError("اطلاعات سفارش درست نیست.")
    if not isinstance(email, str):
        raise ValidationError(GMAIL_ERROR)
    email = normalize_gmail(email)
    if not email and checkout_email_required(account):
        raise ValidationError(CHECKOUT_EMAIL_REQUIRED, code="email_required")
    name = _code_name(discount_code)
    requested_code_id = (
        DiscountCode.objects.filter(code=name).values_list("pk", flat=True).first()
        if name
        else None
    )
    if name and requested_code_id is None:
        raise ValidationError("این کد تخفیف درست نیست.")
    pending = OrderItem.objects.filter(
        order_id=OuterRef("pk"), status=OrderItem.Status.PENDING_PAYMENT
    )
    existing = list(
        Order.objects.select_for_update(of=("self",))
        .filter(user=account)
        .filter(Exists(pending))
        .order_by("pk")
    )
    holiday.lock()
    if holiday.current() is not None:
        raise ValidationError(holiday.CHECKOUT_CLOSED, code="holiday")
    existing_ids = [order.pk for order in existing]
    plan_ids = set(
        OrderItem.objects.filter(order_id__in=existing_ids).values_list("plan_id", flat=True)
    )
    plan_ids.update(line.plan.pk for line in lines)
    plans = _plans(sorted(plan_ids), lock=True)
    code_ids = {order.discount_code_id for order in existing if order.discount_code_id}
    if requested_code_id is not None:
        code_ids.add(requested_code_id)
    codes = {
        code.pk: code
        for code in DiscountCode.objects.select_for_update().filter(pk__in=code_ids).order_by("pk")
    }
    items = list(
        OrderItem.objects.select_for_update()
        .filter(order_id__in=existing_ids)
        .defer("customer_input")
        .order_by("pk")
    )
    at = timezone.now()
    for order in existing:
        if order.unpaid_expires_at <= at:
            _release(
                order,
                [item for item in items if item.order_id == order.pk],
                plans,
                codes.get(order.discount_code_id) if order.discount_code_id else None,
                at=at,
                reason=OrderItem.CancelReason.EXPIRED_UNPAID,
            )
        else:
            raise UnpaidOrderExists(order)
    check_order_limit(account)
    code = codes.get(requested_code_id) if requested_code_id is not None else None
    if name and (code is None or code.code != name):
        raise ValidationError("این کد تخفیف درست نیست.")
    purchase = _price(user_id=account.pk, lines=lines, plans=plans, code=code, at=at)
    _check_renewals(account, lines, lock=True)
    current_terms = purchase.terms_digest() if isinstance(expected_terms, str) else purchase.terms()
    if expected_terms is not None and current_terms != expected_terms:
        raise ValidationError(
            "قیمت یا شرایط خرید تغییر کرده است. مبلغ و شرایط جدید را ببینید و دوباره سفارش را ثبت کنید.",
            code="quote_changed",
        )
    inputs = {
        line.plan.pk: normalize_customer_input(line.plan.input_type, line.customer_input)
        for line in purchase.lines
    }
    try:
        with transaction.atomic():
            order = Order.objects.create(
                user=account,
                subtotal=purchase.subtotal,
                total_amount=purchase.total,
                discount_code=code,
                discount_amount=purchase.discount,
                discount_snapshot=purchase.discount_snapshot,
                policy_snapshot=purchase.policy_snapshot,
                placement_email=email or account.email,
                placement_phone=account.phone or "",
                channel=channel,
                created_at=at,
                unpaid_expires_at=at + timedelta(hours=24),
                **(
                    {"checkout_id": checkout_id, "submission_digest": submission_digest}
                    if checkout_id
                    else {}
                ),
            )
    except IntegrityError:
        if checkout_id and (
            replay := replay_checkout(
                user=account, checkout_id=checkout_id, submission_digest=submission_digest
            )
        ):
            return replay
        raise
    OrderSupportIdentifier.objects.create(order=order)
    created: list[OrderItem] = []
    for line in purchase.lines:
        debited = line.plan.stock_quantity is not None
        if line.plan.stock_quantity is not None:
            line.plan.stock_quantity -= line.quantity
            Plan.objects.filter(pk=line.plan.pk).update(stock_quantity=line.plan.stock_quantity)
        if line.plan.supplier_stock is not None:
            # So the supplier's last unit is not sold twice before its next list. The check of the
            # supply counts open orders itself, and is the only one to give a cancelled one back.
            line.plan.supplier_stock -= line.quantity
            Plan.objects.filter(pk=line.plan.pk).update(supplier_stock=line.plan.supplier_stock)
        for _ in range(line.quantity):
            item = OrderItem.objects.create(
                order=order,
                plan=line.plan,
                price_snapshot=line.price,
                cost_snapshot=line.plan.cost_price,
                product_snapshot=line.snapshot,
                customer_input=inputs[line.plan.pk],
                input_received_at=(
                    at
                    if line.snapshot["requires_customer_input"]
                    and not line.snapshot["telegram_required"]
                    else None
                ),
                stock_debited=debited,
                renews_id=line.renews_id,
            )
            OrderItemEvent.objects.create(
                order_item=item,
                from_status=None,
                to_status=item.status,
                actor=OrderItemEvent.Actor.CUSTOMER,
                actor_user=account,
            )
            created.append(item)
    if code is not None:
        terms = purchase.discount_snapshot
        covered = {
            item.pk: item.price_snapshot
            for item in created
            if terms["scope"] == DiscountCode.Scope.ALL or item.plan.product_id in terms["products"]
        }
        for pk, share in discount_shares(covered, purchase.discount).items():
            if share:
                OrderItem.objects.filter(pk=pk).update(discount_share=share)
        DiscountRedemption.objects.create(
            discount_code=code, user=account, order=order, amount=purchase.discount
        )
        code.used_count += 1
        code.save(update_fields=["used_count"])
    # The checkout says so when it asks for this.
    if save_email and email and not account.email:
        User.objects.filter(pk=account.pk).update(email=email)
    from apps.orders import operator_events

    operator_events.record_order_placed(order, at=at)
    return order


def _payable(item: OrderItem) -> bool:
    """Money that comes after the deadline still counts, and so does money its customer had sent
    before cancelling. What the shop cancelled stays cancelled."""
    return item.status == OrderItem.Status.PENDING_PAYMENT or (
        item.status == OrderItem.Status.CANCELLED
        and item.cancel_reason
        in (
            OrderItem.CancelReason.EXPIRED_UNPAID,
            OrderItem.CancelReason.CUSTOMER_BEFORE_PAYMENT,
        )
    )


PAYMENT_CLOSED = gettext_lazy("دیگر نمی‌توانید برای این سفارش پرداخت ثبت کنید.")
PAYMENT_DETAILS_DELETED = gettext_lazy(
    "اطلاعاتی که مشتری برای این سفارش فرستاده بود، ۳۰ روز پس از لغو حذف شده است و دیگر "
    "نمی‌توانید برای آن پرداخت ثبت کنید. از مشتری بخواهید سفارش جدید ثبت کند یا مبلغ را برگردانید."
)


def payment_refusal(
    order: Order,
    *,
    items: Sequence[OrderItem] | None = None,
    payment_id: int | None = None,
) -> Any:
    """Why a manual payment cannot be recorded on `order`, or None when it can."""
    if order.total_amount <= 0:
        return PAYMENT_CLOSED
    payments = order.payments.filter(status__in=["created", "initiated", "verified"])
    if payment_id is not None:
        payments = payments.exclude(pk=payment_id)
    if payments.exists():
        return PAYMENT_CLOSED
    if items is None:
        items = list(order.items.defer("customer_input"))
    if not items:
        return PAYMENT_CLOSED
    for item in items:
        facts = item.product_snapshot
        if (
            not _payable(item)
            or type(facts.get("telegram_required")) is not bool
            or facts.get("input_type") not in ("none", "email", "username")
            or facts.get("requires_customer_input") is not (facts.get("input_type") != "none")
            or (
                facts.get("requires_customer_input")
                and not facts["telegram_required"]
                and item.input_received_at is None
            )
            or type(facts.get("delivery_hours")) is not int
            or not 1 <= facts["delivery_hours"] <= 48
        ):
            return PAYMENT_CLOSED
    # Eligibility checks presence without decrypting input on the order page.
    missing = set(
        OrderItem.objects.filter(
            pk__in=[item.pk for item in items if item.product_snapshot["requires_customer_input"]]
        )
        .annotate(input_length=Length(Cast("customer_input", TextField())))
        .filter(input_length=0)
        .values_list("pk", flat=True)
    )
    if not missing:
        return None
    if order.cancelled_at is not None and any(
        item.pk in missing
        and (item.input_received_at is not None or item.product_snapshot["telegram_required"])
        for item in items
    ):
        return PAYMENT_DETAILS_DELETED
    return PAYMENT_CLOSED


def can_pay_order(
    order: Order,
    *,
    items: Sequence[OrderItem] | None = None,
    payment_id: int | None = None,
) -> bool:
    return payment_refusal(order, items=items, payment_id=payment_id) is None


@transaction.atomic
def mark_order_paid(*, order: Order, payment: Any, actor: User) -> None:
    if not (
        actor.is_active
        and actor.is_staff
        and actor.has_perms(["orders.change_order", "orders.change_orderitem"])
        and payment.order_id == order.pk
        and payment.status == "verified"
        and payment.amount == order.total_amount
        and payment.verified_at is not None
    ):
        raise PermissionDenied
    User.objects.select_for_update(no_key=True).get(pk=order.user_id)
    order = Order.objects.select_for_update().get(pk=order.pk)
    holiday.lock()
    opened = holiday.current()
    plans: dict[int, Plan] = {}
    code: DiscountCode | None = None
    let_go = order.created_at <= timezone.now() - SUPPLIER_HOLD
    if order.cancelled_at or let_go:
        plans = _plans(list(order.items.values_list("plan_id", flat=True)), lock=True)
        code = (
            DiscountCode.objects.select_for_update().filter(pk=order.discount_code_id).first()
            if order.discount_code_id
            else None
        )
    items = list(order.items.select_for_update().defer("customer_input").order_by("pk"))
    if refusal := payment_refusal(order, items=items, payment_id=payment.pk):
        raise ValidationError(refusal)
    if order.cancelled_at:
        _reclaim(order, items, plans, code)
    elif let_go:
        _take_from_suppliers(items, plans)
    events.emit("payment_confirmed", payment.pk, order.pk)
    for item in items:
        before = item.status
        item.status, item.cancel_reason = OrderItem.Status.QUEUED, None
        item.paid_at = payment.verified_at
        item.due_at = delivery_deadline(
            paid_at=item.paid_at,
            delivery_hours=item.product_snapshot["delivery_hours"],
            requires_input=item.clock_requires_input,
            input_received_at=item.input_received_at,
        )
        holiday.hold(item, item.paid_at, opened)
        item.save(
            update_fields=[
                "status",
                "cancel_reason",
                "stock_debited",
                "paid_at",
                "due_at",
                "sla_paused_at",
            ]
        )
        event = OrderItemEvent.objects.create(
            order_item=item,
            from_status=before,
            to_status=item.status,
            actor=OrderItemEvent.Actor.OPERATOR,
            actor_user=actor,
        )
        if item.product_snapshot["telegram_required"]:
            request_input(
                order_id=order.pk, item_id=item.pk, actor=actor, expected_event_id=event.pk
            )
    from apps.orders import operator_events

    operator_events.record_payment_confirmed(order, payment)


def undo_payment_refusal(items: Iterable[OrderItem]) -> Any | None:
    """Why the payment of these items must stay: every one of them has to be waiting still."""
    statuses = {item.status for item in items}
    if statuses & {OrderItem.Status.CANCELLED, OrderItem.Status.REFUNDED}:
        return gettext_lazy(
            "یکی از محصولات این سفارش لغو شده است، پس ثبت پرداخت را نمی‌توانید لغو کنید."
        )
    if statuses - {OrderItem.Status.QUEUED, OrderItem.Status.AWAITING_INPUT}:
        return gettext_lazy(
            "یکی از محصولات این سفارش تحویل داده شده است، پس ثبت پرداخت را نمی‌توانید لغو کنید."
        )
    return None


def reopened_by_payment(order: Order) -> bool:
    """Whether the order was closed when its latest payment found it."""
    return (
        OrderItemEvent.objects.filter(
            order_item__order=order,
            from_status__in=[OrderItem.Status.PENDING_PAYMENT, OrderItem.Status.CANCELLED],
            to_status=OrderItem.Status.QUEUED,
        )
        .latest("pk")
        .from_status
        == OrderItem.Status.CANCELLED
    )


def mark_order_unpaid(*, order: Order, actor: User, note: str) -> None:
    """`mark_order_paid` taken back; undo_payment holds the buyer, order and payment locks. The
    order returns to where the payment found it: waiting for payment, or closed."""
    reopened = reopened_by_payment(order)
    plans: dict[int, Plan] = {}
    code: DiscountCode | None = None
    if reopened:
        plans = _plans(list(order.items.values_list("plan_id", flat=True)), lock=True)
        if order.discount_code_id is not None:
            codes = DiscountCode.objects.select_for_update()
            code = codes.filter(pk=order.discount_code_id).first()
    items = list(order.items.select_for_update().defer("customer_input").order_by("pk"))
    if refusal := undo_payment_refusal(items):
        raise ValidationError(refusal)
    undone = []
    for item in items:
        before, item.status = item.status, OrderItem.Status.PENDING_PAYMENT
        item.paid_at = item.due_at = item.sla_paused_at = item.input_requested_at = None
        item.input_notice, item.input_cancel_on = OrderItem.InputNotice.NONE, None
        item.input_question = ""
        if item.product_snapshot["telegram_required"]:
            item.input_received_at = None  # asked for only once an order is paid
        item.save(
            update_fields=[
                "status",
                "paid_at",
                "due_at",
                "sla_paused_at",
                "input_requested_at",
                "input_notice",
                "input_cancel_on",
                "input_question",
                "input_received_at",
            ]
        )
        undone.append(_input_event(item, actor, before, note))
    if not reopened:
        # A whole day whatever was left: the shop had told this customer they had paid.
        order.unpaid_expires_at = unpaid_deadline()
        order.save(update_fields=["unpaid_expires_at"])
        events.emit("payment_undone", undone[0].pk, order.pk, due_at=order.unpaid_expires_at)
        return
    # A payment is taken only after one of two endings, and the history says whose it was.
    closed = OrderItemEvent.objects.filter(
        order_item__order=order,
        from_status=OrderItem.Status.PENDING_PAYMENT,
        to_status=OrderItem.Status.CANCELLED,
    ).earliest("pk")
    _release(
        order,
        items,
        plans,
        code,
        at=closed.created_at,
        reason=(
            OrderItem.CancelReason.EXPIRED_UNPAID
            if closed.actor == OrderItemEvent.Actor.SYSTEM
            else OrderItem.CancelReason.CUSTOMER_BEFORE_PAYMENT
        ),
        notice="payment_undone",
    )


def _take_from_suppliers(items: Sequence[OrderItem], plans: dict[int, Plan]) -> None:
    """The check of the supply counts a paid order from the next minute on. Until then nobody
    else buys its units."""
    for item in items:
        plan = plans[item.plan_id]
        if plan.supplier_stock:
            plan.supplier_stock -= 1
    for plan in plans.values():
        Plan.objects.filter(pk=plan.pk).update(supplier_stock=plan.supplier_stock)


def _reclaim(
    order: Order, items: Sequence[OrderItem], plans: dict[int, Plan], code: DiscountCode | None
) -> None:
    """Takes back what an unpaid order gave up when it ended. Its money is in hand, so nothing here
    refuses it: it takes the units that are left, and keeps the discount its total was paid with
    even when the code has run out since."""
    for item in items:
        plan = plans[item.plan_id]
        # Only a unit really taken goes back to stock if the item is cancelled later.
        item.stock_debited = bool(plan.stock_quantity)
        if plan.stock_quantity:
            plan.stock_quantity -= 1
    for plan in plans.values():
        Plan.objects.filter(pk=plan.pk).update(stock_quantity=plan.stock_quantity)
    _take_from_suppliers(items, plans)
    redemption = DiscountRedemption.objects.filter(order=order, released_at__isnull=False)
    if code is not None and redemption.update(released_at=None):
        code.used_count += 1
        code.save(update_fields=["used_count"])
    order.cancelled_at = None
    order.save(update_fields=["cancelled_at"])


def _input_item(
    *,
    order_id: int,
    item_id: int,
    actor: User,
    operator_only: bool,
    perms: Sequence[str] = (),
    then: Callable[[Order], None] | None = None,
) -> tuple[OrderItem, User]:
    """Locks buyer, order and item; `then` locks what sits between order and item."""
    account = User.objects.filter(pk=actor.pk, is_active=True).first()
    if account is None or (
        (account.is_staff or operator_only)
        and not (
            account.is_staff
            and account.has_perms(["orders.change_order", "orders.change_orderitem", *perms])
        )
    ):
        raise PermissionDenied
    orders = Order.objects.filter(pk=order_id)
    if not account.is_staff:
        orders = orders.filter(user_id=account.pk)
    return _locked_item(orders, item_id, then), account


def _locked_item(
    orders: QuerySet[Order], item_id: int, then: Callable[[Order], None] | None = None
) -> OrderItem:
    owner_id = orders.values_list("user_id", flat=True).first()
    if owner_id is None:
        raise PermissionDenied
    User.objects.select_for_update(no_key=True).get(pk=owner_id)
    order = orders.select_for_update().get()
    if then is not None:
        then(order)
    item = order.items.select_for_update().defer("customer_input").filter(pk=item_id).first()
    if item is None:
        raise PermissionDenied
    return item


def _input_replay(
    item: OrderItem, expected_event_id: int, before: str, after: str, *, customer: bool = False
) -> bool:
    latest = item.events.order_by("-pk").first()
    if latest is not None and latest.pk == expected_event_id:
        return False
    if latest is not None and (latest.from_status, latest.to_status) == (before, after):
        previous = item.events.filter(pk__lt=latest.pk).order_by("-pk").first()
        if previous is not None and previous.pk == expected_event_id:
            return True
    if customer:
        raise ValidationError("وضعیت این خرید تغییر کرده است. صفحه را دوباره باز کنید.")
    raise ValidationError(ITEM_MOVED)


def _input_event(
    item: OrderItem,
    account: User | None,
    before: str,
    note: str = "",
    *,
    notification: str = "",
    customer: bool = False,
    claim_reason: str = "",
) -> OrderItemEvent:
    if account is None:
        actor = OrderItemEvent.Actor.SYSTEM
    elif customer:  # the website form, even when its buyer is staff
        actor = OrderItemEvent.Actor.CUSTOMER
    else:
        actor = OrderItemEvent.Actor.OPERATOR if account.is_staff else OrderItemEvent.Actor.CUSTOMER
    event = OrderItemEvent.objects.create(
        order_item=item,
        from_status=before,
        to_status=item.status,
        actor=actor,
        actor_user=account,
        note=note,
        claim_reason=claim_reason,
    )
    if notification:
        due_at = input_last_day(item) if notification == "input_requested" else item.due_at
        events.emit(notification, event.pk, item.order_id, item_id=item.pk, due_at=due_at)
    return event


INPUT_QUESTION_LENGTH = 300


@transaction.atomic
def request_input(
    *, order_id: int, item_id: int, actor: User, expected_event_id: int, question: str = ""
) -> OrderItem:
    """`question` says what was wrong with the details, in words the customer reads."""
    question = question.strip()
    item, account = _input_item(
        order_id=order_id,
        item_id=item_id,
        actor=actor,
        operator_only=True,
        then=lambda _order: holiday.lock(),
    )
    if _input_replay(
        item, expected_event_id, OrderItem.Status.QUEUED, OrderItem.Status.AWAITING_INPUT
    ):
        if question != item.input_question:
            raise ValidationError(
                gettext_lazy("اطلاعات این محصول قبلاً خواسته شده و متن این فرم ذخیره نشد.")
            )
        return item
    if item.status != OrderItem.Status.QUEUED or item.paid_at is None:
        raise ValidationError(gettext_lazy("این محصول در صف تحویل نیست."))
    if len(question) > INPUT_QUESTION_LENGTH:
        raise ValidationError(gettext_lazy("پیام به مشتری را کوتاه‌تر کنید."), code="question")
    item.input_requested_at, item.input_question = timezone.now(), question
    # A clock a holiday already stopped stays stopped from then; no stopped time is lost.
    if item.due_at is not None:
        item.sla_paused_at = item.sla_paused_at or item.input_requested_at
    item.status = OrderItem.Status.AWAITING_INPUT
    # A new episode starts its ladder again.
    item.input_notice, item.input_cancel_on = OrderItem.InputNotice.NONE, None
    item.save(
        update_fields=[
            "status",
            "input_requested_at",
            "input_question",
            "sla_paused_at",
            "input_notice",
            "input_cancel_on",
        ]
    )
    _input_event(item, account, OrderItem.Status.QUEUED, notification="input_requested")
    return item


@transaction.atomic
def _receive_input(
    *,
    order_id: int,
    item_id: int,
    actor: User,
    expected_event_id: int,
    first: bool,
    customer_input: str | None = None,
    corrected: str = "",
) -> OrderItem:
    """`customer_input` comes from the customer's own form, `corrected` from the operator, who
    received it in the chat."""
    item, account = _input_item(
        order_id=order_id,
        item_id=item_id,
        actor=actor,
        operator_only=customer_input is None,
        then=lambda _order: holiday.lock(),
    )
    if _input_replay(
        item,
        expected_event_id,
        OrderItem.Status.AWAITING_INPUT,
        OrderItem.Status.QUEUED,
        customer=customer_input is not None,
    ):
        # Only the customer's own repeat; after the operator's receipt their input went nowhere.
        receipt = item.events.latest("pk")
        if customer_input is not None and (receipt.actor, receipt.actor_user_id) != (
            OrderItemEvent.Actor.CUSTOMER,
            account.pk,
        ):
            raise ValidationError("وضعیت این خرید تغییر کرده است. صفحه را دوباره باز کنید.")
        if corrected and receipt.actor_user_id != account.pk:
            raise ValidationError(ITEM_MOVED)
        # The same details again are a repeat; other ones were not saved, and that is said.
        again = customer_input if customer_input is not None else corrected.strip()
        kind = item.product_snapshot["input_type"]
        if again and normalize_customer_input(kind, again) != item.customer_input:
            if customer_input is not None:
                raise ValidationError(
                    "اطلاعاتتان را پیش از این دریافت کرده بودیم و متن جدید ذخیره نشد."
                    " اگر می‌خواهید آن را عوض کنید، در تلگرام به پشتیبانی بگویید."
                )
            raise ValidationError(
                gettext_lazy("اطلاعات فعال‌سازی پیش از این ذخیره شده بود و مقدار جدید ذخیره نشد.")
            )
        return item
    if (
        item.status != OrderItem.Status.AWAITING_INPUT
        or item.paid_at is None
        or (item.due_at is None) != first
    ):
        if customer_input is not None:
            raise ValidationError("الان برای این خرید اطلاعاتی نخواسته‌ایم.")
        raise ValidationError(gettext_lazy("الان برای این محصول از مشتری اطلاعاتی نخواسته‌ایم."))
    fields = ["status", "due_at", "input_received_at", "sla_paused_at", "input_question"]
    item.input_question = ""
    if customer_input is not None:
        if not can_submit_customer_input(item):
            raise ValidationError("الان برای این خرید اطلاعاتی نخواسته‌ایم.")
        item.customer_input = normalize_customer_input(
            item.product_snapshot["input_type"], customer_input
        )
        fields.append("customer_input")
    elif corrected.strip():
        if not can_correct_input(item):
            raise ValidationError(
                gettext_lazy("برای این محصول اطلاعات جدید را اینجا نمی‌توانید ذخیره کنید."),
                code="corrected",
            )
        try:
            item.customer_input = normalize_customer_input(
                item.product_snapshot["input_type"], corrected
            )
        except ValidationError as error:
            raise ValidationError(" ".join(error.messages), code="corrected") from None
        fields.append("customer_input")
    at = timezone.now()
    opened = holiday.current()
    if first:
        item.input_received_at = at
        item.due_at = delivery_deadline(
            paid_at=item.paid_at,
            delivery_hours=item.product_snapshot["delivery_hours"],
            requires_input=item.clock_requires_input,
            input_received_at=item.input_received_at,
        )
        holiday.hold(item, at, opened)
    elif item.sla_paused_at is None or item.due_at is None:
        raise ValidationError(gettext_lazy("مهلت تحویل این محصول در حال محاسبه است."))
    elif opened is None:
        item.due_at = resumed_deadline(item.due_at, item.sla_paused_at, at)
        item.sla_paused_at = None
    # During a holiday the stop runs on, and its end moves the deadline once for all of it.
    item.status = OrderItem.Status.QUEUED
    item.save(update_fields=fields)
    event = _input_event(
        item, account, OrderItem.Status.AWAITING_INPUT, customer=customer_input is not None
    )
    if customer_input is not None:
        from apps.orders import operator_events

        operator_events.record_input_received(item, event)
    return item


def can_correct_input(item: OrderItem) -> bool:
    """Whether the operator may store the details a chat brought: an email or a username only.
    A password is never typed into the panel's order page."""
    return bool(
        item.product_snapshot.get("telegram_required") is False
        and item.product_snapshot.get("requires_customer_input") is True
        and item.product_snapshot.get("input_type") in ("email", "username")
    )


def can_submit_customer_input(item: OrderItem) -> bool:
    return bool(
        item.status == OrderItem.Status.AWAITING_INPUT
        and item.paid_at is not None
        and item.due_at is not None
        and item.sla_paused_at is not None
        and can_correct_input(item)
    )


def submit_customer_input(
    *, order_id: int, item_id: int, actor: User, expected_event_id: int, customer_input: str
) -> OrderItem:
    return _receive_input(
        order_id=order_id,
        item_id=item_id,
        actor=actor,
        expected_event_id=expected_event_id,
        first=False,
        customer_input=customer_input,
    )


def receive_input(*, order_id: int, item_id: int, actor: User, expected_event_id: int) -> OrderItem:
    return _receive_input(
        order_id=order_id,
        item_id=item_id,
        actor=actor,
        expected_event_id=expected_event_id,
        first=True,
    )


def resume_input(
    *, order_id: int, item_id: int, actor: User, expected_event_id: int, corrected: str = ""
) -> OrderItem:
    return _receive_input(
        order_id=order_id,
        item_id=item_id,
        actor=actor,
        expected_event_id=expected_event_id,
        first=False,
        corrected=corrected,
    )


# ADR-0009's input-timeout ladder, counted from the waiting episode's request and paused by
# nothing: a reminder after 48 hours, the operator's flag after seven days, a final
# warning from the 14th and the system's cancellation seven days after that warning.
INPUT_REMINDER_AFTER = timedelta(hours=48)
INPUT_ESCALATION_DAYS = 7
INPUT_WARNING_DAYS = INPUT_TIMEOUT_DAYS - INPUT_FINAL_DAYS
INPUT_TIMEOUT_HOUR = support.CLOSES - 1
INPUT_TIMEOUT_NOTE = "اطلاعات فعال‌سازی تا پایان مهلت به دستمان نرسید."


def input_escalation_cutoff(now: datetime) -> datetime:
    """A waiting episode requested before this moment has waited more than seven days."""
    return now - timedelta(days=INPUT_ESCALATION_DAYS)


@transaction.atomic
def advance_input_ladder(*, item_id: int, requested_at: datetime, now: datetime) -> str:
    """Takes a waiting item one step: the notice now due, or the cancellation.

    The sweep chose the item from an unlocked read. Under the locks, a receipt, a newer
    request or another sweep may already have won, and then nothing happens.
    """
    plans: dict[int, Plan] = {}
    order_id = OrderItem.objects.filter(pk=item_id).values_list("order_id", flat=True).first()
    if order_id is None:
        return ""
    item = _locked_item(
        Order.objects.filter(pk=order_id), item_id, lambda order: _lock_money(order, item_id, plans)
    )
    if item.status != OrderItem.Status.AWAITING_INPUT or item.input_requested_at != requested_at:
        return ""
    today = timezone.localdate(now)
    timeout_day = input_timeout_day(item, today)
    # Never before the final warning: unwarned, the day is still ahead, whatever today is.
    if today >= timeout_day:
        # Details sent late on the last day are recorded by hand during the next day's
        # support hours, so that day cancels only from its last support hour.
        if today == timeout_day and timezone.localtime(now).hour < INPUT_TIMEOUT_HOUR:
            return ""
        reason = OrderItem.CancelReason.INPUT_TIMEOUT
        _cancel_paid(item, None, plans, reason, INPUT_TIMEOUT_NOTE, today)
        return "item_cancelled"
    if today >= timezone.localdate(requested_at) + timedelta(days=INPUT_WARNING_DAYS):
        notice, template = OrderItem.InputNotice.FINAL, "input_final_warning"
    elif now >= requested_at + INPUT_REMINDER_AFTER:
        notice, template = OrderItem.InputNotice.REMINDER, "input_reminder"
    else:
        return ""
    if item.input_notice >= notice:
        return ""
    last_day = input_last_day(item, today)
    item.input_notice = notice
    if notice == OrderItem.InputNotice.FINAL:
        item.input_cancel_on = timeout_day
    item.save(update_fields=["input_notice", "input_cancel_on"])
    request = item.events.filter(
        from_status=OrderItem.Status.QUEUED, to_status=OrderItem.Status.AWAITING_INPUT
    ).latest("pk")
    # Keyed by the episode's request, so each notice reaches the customer once an episode.
    events.emit(template, request.pk, item.order_id, item_id=item.pk, due_at=last_day)
    return template


def run_input_ladder() -> int:
    """The hourly sweep. It acts only while support is open, so no notice arrives at night
    and the operator is at hand when an item is cancelled."""
    now = timezone.now()
    if in_support_window(now) != now:
        return 0
    waiting = (
        OrderItem.objects.filter(
            status=OrderItem.Status.AWAITING_INPUT,
            input_requested_at__lte=now - INPUT_REMINDER_AFTER,
        )
        .order_by("input_requested_at", "pk")
        .values_list("pk", "input_requested_at")
    )
    stepped = 0
    for item_id, requested_at in waiting:
        try:
            stepped += bool(
                advance_input_ladder(
                    item_id=item_id, requested_at=cast(datetime, requested_at), now=now
                )
            )
        except Exception as error:  # one item must not stop every later item's ladder
            logger.error("Input ladder needs review for item %s: %s", item_id, type(error).__name__)
    return stepped


_NOT_UNPAID = gettext_lazy("از این بخش فقط سفارش‌های در انتظار پرداخت را می‌توان لغو کرد.")


def unpaid_cancellation_refusal(items: Iterable[OrderItem]) -> Any | None:
    """Why the shop cannot cancel these items as an unpaid order. One its customer or the sweep
    has closed keeps that reason: a payment can still reach it, unlike what the shop cancelled."""
    statuses = {item.status for item in items}
    if statuses == {OrderItem.Status.CANCELLED}:
        return gettext_lazy("این سفارش قبلاً لغو شده است.")
    if not statuses or statuses - {OrderItem.Status.PENDING_PAYMENT, OrderItem.Status.CANCELLED}:
        return _NOT_UNPAID
    return None


def _release(
    order: Order,
    items: Sequence[OrderItem],
    plans: dict[int, Plan],
    code: DiscountCode | None,
    *,
    at: datetime,
    reason: str,
    actor: User | None = None,
    note: str = "",
    notice: str = "item_cancelled",
) -> bool:
    if items and all(item.status == OrderItem.Status.CANCELLED for item in items):
        return False
    if not items or any(
        item.status not in (OrderItem.Status.PENDING_PAYMENT, OrderItem.Status.CANCELLED)
        for item in items
    ):
        raise ValidationError(_NOT_UNPAID)
    # Legacy orders may already contain individually cancelled units.
    pending = [item for item in items if item.status == OrderItem.Status.PENDING_PAYMENT]
    quantities = Counter(item.plan_id for item in pending if item.stock_debited)
    for plan_id in sorted(quantities):
        plan = plans[plan_id]
        if plan.stock_quantity is not None:
            quantity = plan.stock_quantity + quantities[plan_id]
            if quantity > 2147483647:
                raise ValidationError(
                    gettext_lazy(
                        "برای لغو این سفارش باید موجودی بررسی شود. در تلگرام به پشتیبانی پیام"
                        " بدهید."
                    )
                )
            plan.stock_quantity = quantity
            Plan.objects.filter(pk=plan_id).update(stock_quantity=quantity)
    _release_redemption(order, code, at)
    released = []
    event_actor = (
        OrderItemEvent.Actor.SYSTEM
        if actor is None
        else (
            OrderItemEvent.Actor.OPERATOR
            if reason == OrderItem.CancelReason.OPERATOR
            else OrderItemEvent.Actor.CUSTOMER
        )
    )
    for item in pending:
        item.status, item.cancel_reason = OrderItem.Status.CANCELLED, reason
        item.save(update_fields=["status", "cancel_reason"])
        event = OrderItemEvent.objects.create(
            order_item=item,
            from_status=OrderItem.Status.PENDING_PAYMENT,
            to_status=item.status,
            actor=event_actor,
            actor_user=actor,
            note=note if reason == OrderItem.CancelReason.OPERATOR else "",
        )
        released.append(event.pk)
    # One cancellation, one message for the whole order, keyed by its first history row.
    events.emit(notice, released[0], order.pk)
    if notice == "item_cancelled":
        from apps.orders import operator_events

        operator_events.record_unpaid_cancelled(
            order, first_event_id=released[0], reason=reason, actor=event_actor, at=at
        )
    order.cancelled_at = at
    order.save(update_fields=["cancelled_at"])
    return True


def _release_redemption(order: Order, code: DiscountCode | None, at: datetime) -> None:
    """Gives an order's code use back once; a use already released stays as it is."""
    redemption = DiscountRedemption.objects.filter(order=order, released_at__isnull=True).first()
    if redemption is None:
        return
    if code is None or code.used_count < 1:
        raise ValidationError(
            gettext_lazy(
                "برای لغو این سفارش باید کد تخفیف بررسی شود. در تلگرام به پشتیبانی پیام بدهید."
            )
        )
    redemption.released_at = at
    redemption.save(update_fields=["released_at"])
    code.used_count -= 1
    code.save(update_fields=["used_count"])


@transaction.atomic
def _cancel(
    *, order_id: int, actor: User | None = None, note: str = "", due_at: datetime | None = None
) -> Order | None:
    if not isinstance(note, str) or len(note) > 2000:
        raise ValidationError(gettext_lazy("متن یادداشت را کوتاه‌تر کنید."))
    note = note.strip()
    account = User.objects.filter(pk=actor.pk, is_active=True).first() if actor else None
    if actor and account is None:
        raise PermissionDenied
    query = Order.objects.filter(pk=order_id)
    if account and not account.is_staff:
        query = query.filter(user_id=account.pk)
    owner_id = query.values_list("user_id", flat=True).first()
    if owner_id is None:
        raise PermissionDenied
    User.objects.select_for_update(no_key=True).get(pk=owner_id)
    order = query.select_for_update(of=("self",)).get()
    if due_at is not None and order.unpaid_expires_at > due_at:
        return None
    # A member of staff cancels an order of their own as its customer, unless they give a reason.
    operator = account is not None and account.is_staff and (account.pk != owner_id or bool(note))
    if operator and not cast(User, account).has_perms(
        ["orders.change_order", "orders.change_orderitem"]
    ):
        raise PermissionDenied
    if operator and not note:
        raise ValidationError(gettext_lazy("دلیل لغو را بنویسید."))
    plans = _plans(list(order.items.values_list("plan_id", flat=True)), lock=True)
    code = (
        DiscountCode.objects.select_for_update().filter(pk=order.discount_code_id).first()
        if order.discount_code_id
        else None
    )
    items = list(order.items.select_for_update().defer("customer_input").order_by("pk"))
    if due_at is not None:
        if not any(item.status == OrderItem.Status.PENDING_PAYMENT for item in items) or any(
            item.status not in (OrderItem.Status.PENDING_PAYMENT, OrderItem.Status.CANCELLED)
            for item in items
        ):
            return None
    if operator and (refusal := unpaid_cancellation_refusal(items)) is not None:
        raise ValidationError(refusal)
    _release(
        order,
        items,
        plans,
        code,
        at=timezone.now(),
        actor=account,
        note=note,
        reason=(
            OrderItem.CancelReason.EXPIRED_UNPAID
            if due_at is not None
            else (
                OrderItem.CancelReason.OPERATOR
                if operator
                else OrderItem.CancelReason.CUSTOMER_BEFORE_PAYMENT
            )
        ),
    )
    return order


def cancel_unpaid_order(*, order_id: int, actor: User, note: str = "") -> Order:
    return cast(Order, _cancel(order_id=order_id, actor=actor, note=note))


def cancel_unpaid_item(*, item_id: int, actor: User, note: str = "") -> OrderItem:
    item = OrderItem.objects.only("pk", "order_id").get(pk=item_id)
    cancel_unpaid_order(order_id=item.order_id, actor=actor, note=note)
    return OrderItem.objects.defer("customer_input").get(pk=item_id)


def expire_unpaid_orders(*, limit: int = 100, user_id: int | None = None) -> int:
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Expiry batches must hold between 1 and 1000 orders.")
    at = timezone.now()
    pending = OrderItem.objects.filter(
        order_id=OuterRef("pk"), status=OrderItem.Status.PENDING_PAYMENT
    )
    orders = Order.objects.filter(unpaid_expires_at__lte=at)
    if user_id is not None:
        orders = orders.filter(user_id=user_id)
    ids = list(
        orders.filter(Exists(pending))
        .order_by(F("expiry_last_attempt_at").asc(nulls_first=True), "unpaid_expires_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )
    processed = 0
    for order_id in ids:
        try:
            if _cancel(order_id=order_id, due_at=at) is not None:
                processed += 1
                continue
        except Exception as error:  # one order must not keep every later order waiting
            logger.error(
                "Unpaid expiry needs review for order %s: %s", order_id, type(error).__name__
            )
        # Failed rows rotate behind unattempted rows, then receive another turn.
        Order.objects.filter(pk=order_id).update(expiry_last_attempt_at=at)
    return processed
