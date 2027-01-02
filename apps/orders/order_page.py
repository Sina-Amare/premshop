"""What the order page tells beside its work: the replacement requests, the history in words, who
opened what, and the times a late delivery can move to.

The order's events are read once and everything here is worked out from that one list, so a long
history costs no further query.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import groupby
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db.models import BooleanField, Case, ExpressionWrapper, F, Q, Value, When
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.core.formatting import panel_jalali, panel_moment, panel_weekday, to_panel_digits
from apps.core.templatetags.fa import panel_name
from apps.orders import status as order_status
from apps.orders.models import (
    ClaimDetail,
    CredentialAccessLog,
    DeliveryField,
    Order,
    OrderItem,
    OrderItemEvent,
)
from apps.orders.panel_steps import Job, Line, input_word
from apps.orders.services import (
    MAX_DELAY_HOURS,
    NO_PRIVATE_NOTE,
    delayed_deadline,
    operator_claim_reasons,
)

S = OrderItem.Status


def order_events(order: Order) -> list[OrderItemEvent]:
    """Every event of the order, oldest first. Of a request's words and answer only whether they
    exist: the words are read by the logged reveal alone."""
    return list(
        OrderItemEvent.objects.filter(order_item__order=order)
        .select_related("actor_user")
        .annotate(
            has_words=ExpressionWrapper(
                Q(claim_detail__text__isnull=False), output_field=BooleanField()
            ),
            has_answer=ExpressionWrapper(
                Q(claim_detail__answer__isnull=False), output_field=BooleanField()
            ),
            telegram=F("claim_detail__telegram"),
        )
        .order_by("created_at", "pk")
    )


@dataclass(frozen=True)
class Request:
    """One replacement request: who asked and why, and how it ended."""

    event: OrderItemEvent
    item: OrderItem
    number: int
    # open, replaced, rejected or cancelled
    outcome: str
    label: str
    tone: str
    answered_at: datetime | None
    answered_by: str
    # The operator's own words, never the customer's to read.
    private_note: str
    has_answer: bool
    answer: str = field(default="", repr=False)

    @property
    def title(self) -> str:
        return claim_title(self.event)


def claim_title(claim: OrderItemEvent) -> str:
    """The reasons are sentences the customer chooses from; in the panel one is a heading."""
    return str(claim.get_claim_reason_display() or claim.note).removesuffix(".")


_OUTCOMES = {
    "open": (_("در انتظار پاسخ شما"), "progress"),
    "replaced": (_("محصول جدید داده شد"), "done"),
    "rejected": (_("رد شد"), "closed"),
    "cancelled": (_("خرید لغو شد"), "closed"),
}


def _outcome(answer: OrderItemEvent | None) -> str:
    if answer is None:
        return "open"
    if answer.to_status != S.DELIVERED:
        return "cancelled"
    # services.reject_claim always leaves a note and a replacement never does, also after the
    # delivered details are deleted.
    return "rejected" if answer.note else "replaced"


def _answers(events: Sequence[OrderItemEvent]) -> dict[int, str]:
    """The shop's answers, which the customer reads too. An unreadable one leaves the page whole."""
    asked = [event.pk for event in events if getattr(event, "has_answer", False)]
    if not asked:
        return {}
    try:
        rows = ClaimDetail.objects.filter(event_id__in=asked).values_list("event_id", "answer")
        return {pk: answer or "" for pk, answer in rows}
    except ImproperlyConfigured:
        return {}


def replacement_requests(
    events: Sequence[OrderItemEvent], items: dict[int, OrderItem], numbers: dict[int, int]
) -> list[Request]:
    """Every request of the order, newest first."""
    answers = _answers(events)
    found = []
    for place, event in enumerate(events):
        if (event.from_status, event.to_status) != (S.DELIVERED, S.REPLACEMENT_REQUESTED):
            continue
        answered = next(
            (
                later
                for later in events[place + 1 :]
                if later.order_item_id == event.order_item_id
                and later.from_status == S.REPLACEMENT_REQUESTED
            ),
            None,
        )
        outcome = _outcome(answered)
        label, tone = _OUTCOMES[outcome]
        note = answered.note if answered is not None and outcome != "replaced" else ""
        found.append(
            Request(
                event=event,
                item=items[event.order_item_id],
                number=numbers[event.order_item_id],
                outcome=outcome,
                label=str(label),
                tone=tone,
                answered_at=answered.created_at if answered else None,
                answered_by=_who(answered) if answered else "",
                private_note="" if note == NO_PRIVATE_NOTE else note,
                has_answer=bool(getattr(event, "has_answer", False)),
                answer=answers.get(event.pk, ""),
            )
        )
    return found[::-1]


_MOVES: dict[tuple[str | None, str], Any] = {
    (None, S.PENDING_PAYMENT): _("سفارش ثبت شد"),
    (S.CANCELLED, S.QUEUED): _("پرداخت ثبت شد و سفارش دوباره باز شد"),
    (S.CANCELLED, S.AWAITING_INPUT): _("پرداخت ثبت شد و سفارش دوباره باز شد"),
    (S.PENDING_PAYMENT, S.QUEUED): _("پرداخت ثبت شد"),
    (S.PENDING_PAYMENT, S.AWAITING_INPUT): _("پرداخت ثبت شد"),
    (S.QUEUED, S.AWAITING_INPUT): _("اطلاعات از مشتری خواسته شد"),
    (S.AWAITING_INPUT, S.QUEUED): _("اطلاعات فعال‌سازی رسید"),
    (S.QUEUED, S.DELIVERED): _("تحویل داده شد"),
    (S.DELIVERED, S.REPLACEMENT_REQUESTED): _("درخواست تعویض ثبت شد"),
    (S.CANCELLED, S.REFUNDED): _("بازپرداخت واریز شد"),
    (S.REFUNDED, S.CANCELLED): _("بانک پول را به حساب فروشگاه برگرداند"),
}


def _words(event: OrderItemEvent) -> tuple[str, str]:
    """What happened, and its colour: a rejected request ends in «تحویل‌شده» all the same, so the
    status alone would call it a delivery."""
    before, after = event.from_status, event.to_status
    if before == after:
        if event.holiday_id:
            return gettext("تعطیلی فروشگاه"), "closed"
        if event.actor == OrderItemEvent.Actor.SYSTEM:
            return gettext("اطلاعات حذف شد"), "closed"
        return gettext("مهلت تحویل عقب رفت"), "attention"
    if before == S.REPLACEMENT_REQUESTED and after == S.DELIVERED:
        if event.note:
            return gettext("درخواست تعویض رد شد"), "closed"
        return gettext("محصول جدید داده شد"), "done"
    if before is not None and after == S.PENDING_PAYMENT:
        return gettext("ثبت پرداخت لغو شد"), "attention"
    tone = order_status.STATES[order_status.tracking_state(after)][1]
    said = _MOVES.get((before, after))
    return str(said or _("لغو شد")), tone


def _who(event: OrderItemEvent) -> str:
    if event.actor == OrderItemEvent.Actor.OPERATOR and event.actor_user is not None:
        return panel_name(event.actor_user)
    return str(event.get_actor_display())


@dataclass(frozen=True)
class Product:
    """One product of the order: its state and dates, and what can be read or recorded on it."""

    line: Line
    number: int
    # Its last event: a form drawn from an older page is refused.
    event_id: int | None
    # The work that stands open at the top of the page is about it.
    is_open: bool
    # That work already holds its details and its account.
    in_work: bool
    warranty_end: date | None
    replaced_at: datetime | None
    # Newest first.
    requests: list[Request]
    # The details are there to open: they are deleted after their time.
    has_account: bool
    # Why a problem can be recorded on it, for an account that may.
    reasons: list[tuple[str, Any]]

    @property
    def input_word(self) -> str:
        return input_word(self.line.item)

    @property
    def readable(self) -> bool:
        return self.has_account or bool(getattr(self.line.item, "has_input", False))


def products(
    lines: Sequence[Line],
    numbers: dict[int, int],
    requests: Sequence[Request],
    job: Job | None,
    last_events: dict[int, int],
    *,
    may_claim: bool,
) -> list[Product]:
    found = []
    for line in lines:
        item = line.item
        own = [request for request in requests if request.item.pk == item.pk]
        found.append(
            Product(
                line=line,
                number=numbers[item.pk],
                event_id=last_events.get(item.pk),
                is_open=job is not None and job.is_about(item.pk),
                in_work=job is not None
                and job.kind in ("deliver", "replace", "waiting")
                and job.is_about(item.pk),
                warranty_end=order_status.warranty_last_day(item),
                replaced_at=next(
                    (row.answered_at for row in own if row.outcome == "replaced"), None
                ),
                requests=own,
                has_account=bool(getattr(item, "has_account", False)),
                reasons=(
                    [
                        (reason, OrderItemEvent.ClaimReason(reason).label)
                        for reason in operator_claim_reasons(item)
                    ]
                    if may_claim and item.status == S.DELIVERED
                    else []
                ),
            )
        )
    return found


@dataclass(frozen=True)
class Moment:
    """What happened at one time, to one product or to several together."""

    words: str
    tone: str
    at: datetime
    who: str
    is_account: bool
    notes: list[str]
    items: list[OrderItem]


def history(events: Sequence[OrderItemEvent], items: dict[int, OrderItem]) -> list[Moment]:
    """The order's events, newest first. What one press did to several products is one row."""
    rows: list[Moment] = []
    seen: dict[tuple[Any, ...], Moment] = {}
    for event in reversed(events):
        words, tone = _words(event)
        notes = [
            str(said)
            for said in (
                event.get_claim_reason_display(),
                "" if event.note == NO_PRIVATE_NOTE else event.note,
            )
            if said
        ]
        minute = event.created_at.replace(second=0, microsecond=0)
        key = (words, minute, event.actor, event.actor_user_id, tuple(notes))
        if (row := seen.get(key)) is not None:
            row.items.insert(0, items[event.order_item_id])
            continue
        seen[key] = row = Moment(
            words=words,
            tone=tone,
            at=event.created_at,
            who=_who(event),
            is_account=event.actor == OrderItemEvent.Actor.OPERATOR
            and event.actor_user is not None,
            notes=notes,
            items=[items[event.order_item_id]],
        )
        rows.append(row)
    return rows


@dataclass(frozen=True)
class Opening:
    """One person opening one thing, every time they did it in a row on one day."""

    row: CredentialAccessLog
    times: list[datetime]
    item: OrderItem

    @property
    def when(self) -> str:
        if len(self.times) == 1:
            return panel_moment(self.times[0])
        clocks = (f"{timezone.localtime(at):%H:%M}" for at in self.times)
        return gettext("%(day)s، %(count)s بار: %(times)s") % {
            "day": panel_jalali(self.times[0]),
            "count": to_panel_digits(len(self.times)),
            "times": gettext("، ").join(map(to_panel_digits, dict.fromkeys(clocks))),
        }


def openings(order: Order, items: dict[int, OrderItem]) -> list[Opening]:
    """Who opened the customer's details and the delivered accounts, newest first. Each opening
    keeps a row of its own; here a run of the same one is one line with each of its times."""
    rows = (
        CredentialAccessLog.objects.filter(order_item__order_id=order.pk)
        .select_related("user")
        .order_by("-created_at", "-pk")
    )
    runs = groupby(
        rows,
        key=lambda row: (
            row.order_item_id,
            row.target,
            row.source,
            row.user_id,
            row.ip,
            timezone.localdate(row.created_at),
        ),
    )
    found = []
    for (item_id, *_rest), run in runs:
        same = list(run)
        found.append(Opening(same[0], [row.created_at for row in same], items[item_id]))
    return found


def last_titles(item: OrderItem) -> list[str]:
    """The names of the lines this product was last delivered with, else its plan: a new set is
    usually written the same way. Only the names, which are not secret; no value is read."""
    last = (
        DeliveryField.objects.filter(
            Q(delivery__order_item_id=item.pk) | Q(delivery__order_item__plan_id=item.plan_id)
        )
        .order_by(
            Case(When(delivery__order_item_id=item.pk, then=Value(0)), default=Value(1)),
            "-delivery_id",
        )
        .values("delivery_id")[:1]
    )
    return list(
        DeliveryField.objects.filter(delivery_id__in=last)
        .order_by("position")
        .values_list("title", flat=True)
    )


def delay_choices(item: OrderItem, at: datetime) -> list[tuple[str, str]]:
    """Every deadline a delay can set, with the hours that lead to it. Support hours bend a delay
    (twelve hours may move a deadline by twenty-four), so what is offered is the time the customer
    will read and not a number of hours."""
    today = timezone.localdate(at)
    near = [gettext("امروز"), gettext("فردا"), gettext("پس‌فردا")]
    found: dict[datetime, tuple[str, str]] = {}
    for hours in range(1, MAX_DELAY_HOURS + 1):
        due = timezone.localtime(delayed_deadline(item, hours, at))
        ahead = (due.date() - today).days
        day = (
            near[ahead]
            if 0 <= ahead < len(near)
            else f"{panel_weekday(due.date())} {panel_jalali(due.date())}"
        )
        if due > at:
            found.setdefault(due, (str(hours), f"{day}{_('،')} {to_panel_digits(f'{due:%H:%M}')}"))
    return list(found.values())
