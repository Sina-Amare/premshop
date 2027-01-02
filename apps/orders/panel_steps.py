"""An order as the operator reads it: each product's state and clock in words, and the one
thing to do next.

The order list and the order page both read it here, so a row and the page behind it never
name a different state, deadline or next step. Every address carries ``return_to``: after an
order is handled, the operator goes back to the list and tab they came from.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from urllib.parse import urlencode

from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, pgettext
from django.utils.translation import gettext_lazy as _

from apps.core.formatting import panel_moment, panel_toman, to_panel_digits
from apps.core.panel_links import with_return_to
from apps.orders import status as order_status
from apps.orders.models import Order, OrderItem, OrderItemEvent
from apps.orders.services import (
    can_submit_customer_input,
    input_escalation_cutoff,
    input_timeout_day,
)
from apps.orders.work import expiry_check
from apps.payments.models import UnmatchedMoney

S = OrderItem.Status
# A deadline is coloured only when it is this close: a list where every clock is amber says
# nothing about which order to take first.
SOON = timedelta(hours=6)
# A list's row names this many products and counts the rest.
_ROW_PRODUCTS = 3


@dataclass(frozen=True)
class Rights:
    """What this account may finish, and whether it may read what a refund comes to. A control
    it could not finish is never drawn."""

    act: bool = False
    cancel: bool = False
    record_payment: bool = False
    execute_refunds: bool = False
    see_refunds: bool = False


@dataclass(frozen=True)
class Line:
    """One product of an order: its state, and the time that matters in that state."""

    item: OrderItem
    state: str
    label: str
    tone: str
    clock: str = ""
    # remaining, soon, overdue, paused or neutral: how the clock is coloured.
    kind: str = "neutral"
    deadline: datetime | None = None
    cancel_on: date | None = None
    # ADR-0009's seven-day rung: the operator follows up before the final warning.
    stale: bool = False
    # What the work needs, for the list's row: the details, the reason, the sum.
    needs: str = ""

    @property
    def paused(self) -> bool:
        return self.kind == "paused"

    @property
    def product(self) -> str:
        return str(self.item.product_snapshot["name"])

    @property
    def plan(self) -> str:
        return str(self.item.product_snapshot["plan_title"])


@dataclass(frozen=True)
class Step:
    """The first thing an order needs, and the product it is about."""

    state: str
    line: Line
    owed: Decimal = Decimal(0)


@dataclass(frozen=True)
class View:
    """An order's products as the list or page shows them, and the step they add up to."""

    shown: list[Line]
    lines: list[Line]
    step: Step | None

    @property
    def rows(self) -> list[Line]:
        """The products a list's row names: those its tab is about, and where the tab is about
        every order, those that wait for work. The rest are counted under them."""
        shown = self.shown
        if len(shown) == len(self.lines):
            shown = [line for line in shown if line.state in _KINDS] or shown
        return shown[:_ROW_PRODUCTS]

    @property
    def elsewhere(self) -> Line | None:
        """The product the next step is about, when the row does not name it."""
        if self.step is None or self.step.line.item.pk in {line.item.pk for line in self.rows}:
            return None
        return self.step.line

    @property
    def rest(self) -> int:
        return len(self.lines) - len(self.rows)


@dataclass(frozen=True)
class Action:
    label: str
    url: str
    primary: bool = False
    danger: bool = False
    # Nothing waits on this order: the list shows a plain link instead of a button.
    quiet: bool = False


@dataclass(frozen=True)
class Job:
    """One piece of work that waits on an order. A delivery, a replacement request and a product
    that waits for details are each about one product; a payment and a refund are about the
    order, so their products come together."""

    kind: str
    lines: list[Line]
    # A clock that stands still while no holiday is open: it can be cancelled, not delivered.
    stopped: bool = False

    @property
    def line(self) -> Line:
        return self.lines[0]

    @property
    def owed(self) -> Decimal:
        return sum((line.item.refund.amount for line in self.lines), start=Decimal(0))

    def is_about(self, item_id: int | None) -> bool:
        return any(line.item.pk == item_id for line in self.lines)


@dataclass(frozen=True)
class Panel:
    """What the order page's first lines say: the work that is open below them, or why none is."""

    title: str
    text: str = ""
    actions: list[Action] = field(default_factory=list)
    # Nothing is left to do here, so the way onward is the page's own button.
    done: bool = False


def duration(seconds: float) -> str:
    """A length of time in words, to the minute: the page does not tick, so a clock with
    seconds would be wrong as soon as it is read."""
    minutes = max(0, int(seconds)) // 60
    if minutes < 1:
        return gettext("کمتر از یک دقیقه")
    days, rest = divmod(minutes, 1440)
    hours, left = divmod(rest, 60)
    figures = {
        "days": to_panel_digits(days),
        "hours": to_panel_digits(hours),
        "minutes": to_panel_digits(left),
    }
    if days:
        return (
            gettext("%(days)s روز و %(hours)s ساعت") % figures
            if hours
            else (gettext("%(days)s روز") % figures)
        )
    if hours:
        return (
            gettext("%(hours)s ساعت و %(minutes)s دقیقه") % figures
            if left
            else (gettext("%(hours)s ساعت") % figures)
        )
    return gettext("%(minutes)s دقیقه") % figures


def time_left(deadline: datetime, at: datetime) -> str:
    seconds = (deadline - at).total_seconds()
    text = gettext("%(time)s از مهلت گذشته") if seconds <= 0 else gettext("%(time)s مانده")
    return text % {"time": duration(abs(seconds))}


def _nearness(deadline: datetime, at: datetime) -> str:
    if deadline <= at:
        return "overdue"
    return "soon" if deadline - at <= SOON else "remaining"


def _since(moment: datetime, at: datetime) -> str:
    seconds = (at - moment).total_seconds()
    if seconds < 60:
        return gettext("همین حالا")
    return gettext("از %(time)s پیش") % {"time": duration(seconds)}


def input_word(item: OrderItem) -> str:
    """What the customer gives for this product, by its own name."""
    return {"email": gettext("جیمیل"), "username": gettext("نام کاربری")}.get(
        item.product_snapshot.get("input_type", ""), gettext("اطلاعات")
    )


def _details(item: OrderItem) -> str:
    if not item.product_snapshot.get("requires_customer_input"):
        return ""
    if item.input_received_at is not None:
        return gettext("%(what)s رسیده") % {"what": input_word(item)}
    return gettext("اطلاعات در تلگرام")


def item_line(item: OrderItem, unpaid_until: datetime, at: datetime, *, sees_refunds: bool) -> Line:
    refund = getattr(item, "refund", None)
    state = order_status.item_state(item, refund, unpaid_until, at)
    # A late product is still queued, but «دیر شده» is the word that says what to do.
    label = gettext("دیر شده") if state == "late" else str(item.get_status_display())
    tone = order_status.panel_tone(item, state)
    facts: dict[str, Any] = {}
    if item.status == S.PENDING_PAYMENT:
        facts = {
            "clock": time_left(unpaid_until, at),
            "kind": _nearness(unpaid_until, at),
            "deadline": unpaid_until,
        }
    elif item.status == S.AWAITING_INPUT:
        facts["needs"] = gettext("%(what)s مشتری") % {"what": input_word(item)}
        if item.sla_paused_at is not None and item.due_at is not None:
            stopped = time_left(item.due_at, item.sla_paused_at)
            facts |= {
                "clock": gettext("مهلت تحویل متوقف است، %(time)s") % {"time": stopped},
                "kind": "paused",
            }
        elif item.input_requested_at is not None:
            facts["clock"] = _since(item.input_requested_at, at)
        if item.input_requested_at is not None:
            facts["cancel_on"] = input_timeout_day(item, timezone.localdate(at))
            facts["stale"] = item.input_requested_at < input_escalation_cutoff(at)
    elif item.status == S.QUEUED:
        facts["needs"] = _details(item)
        if item.due_at is None:
            facts["clock"] = gettext("مهلت ثبت نشده است")
        elif item.sla_paused_at is not None:
            stopped = time_left(item.due_at, item.sla_paused_at)
            facts |= {
                "clock": gettext("متوقف در تعطیلی، %(time)s") % {"time": stopped},
                "kind": "paused",
            }
        else:
            facts |= {
                "clock": time_left(item.due_at, at),
                "kind": _nearness(item.due_at, at),
                "deadline": item.due_at,
            }
    elif item.status == S.REPLACEMENT_REQUESTED:
        reason = getattr(item, "claim_reason", "")
        facts["needs"] = (
            str(OrderItemEvent.ClaimReason(reason).label).removesuffix(".") if reason else ""
        )
        claimed = getattr(item, "claimed_at", None)
        if claimed is not None:
            facts["clock"] = _since(claimed, at)
    elif state == "refund_owed" and refund is not None:
        # What waits leads, and that the purchase was cancelled stands behind it. Whoever may not
        # see refunds still has to know that money waits, only not how much.
        label, tone = pgettext("one order", "بازپرداخت در انتظار واریز"), "attention"
        facts = {
            "clock": _since(refund.created_at, at),
            "needs": panel_toman(refund.amount) if sees_refunds else "",
        }
    return Line(item=item, state=state, label=label, tone=tone, **facts)


def _urgency(line: Line) -> tuple[bool, float, int]:
    moment = {
        "awaiting_input": line.item.input_requested_at,
        "replacement": getattr(line.item, "claimed_at", None),
    }.get(line.state, line.item.due_at)
    return (moment is None, moment.timestamp() if moment else 0.0, line.item.pk)


def next_step(lines: Iterable[Line]) -> Step | None:
    """What the order needs first. Every product counts, whatever tab the list shows."""
    # A holiday's stopped product asks nothing until it ends, so it never hides work that waits.
    open_lines = [line for line in lines if not (line.item.status == S.QUEUED and line.paused)]
    first = order_status.operator_next(line.state for line in open_lines)
    if first is None:
        return None
    same = sorted((line for line in open_lines if line.state == first), key=_urgency)
    owed = sum(
        (line.item.refund.amount for line in same if first == "refund_owed"), start=Decimal(0)
    )
    return Step(first, same[0], owed)


def order_view(order: Order, at: datetime, *, sees_refunds: bool) -> View:
    """The order's products and next step. A tab lists one kind of product, while the step
    weighs all of them, which the list then prefetches as ``every_item``."""

    def read(items: Iterable[OrderItem]) -> list[Line]:
        return [
            item_line(item, order.unpaid_expires_at, at, sees_refunds=sees_refunds)
            for item in items
        ]

    shown = read(order.items.all())
    every = getattr(order, "every_item", None)
    lines = shown if every is None else read(every)
    return View(shown, lines, next_step(lines))


_KINDS = {
    "late": "deliver",
    "queued": "deliver",
    "replacement": "replace",
    "awaiting_input": "waiting",
    "refund_owed": "refund",
    "unpaid": "unpaid",
}


def jobs(lines: Sequence[Line], holiday_open: bool) -> list[Job]:
    """All the work that waits on an order, the most urgent first, in the order the list ranks it.
    A product a holiday holds comes last: it may be delivered, and nothing asks for it yet."""
    found: list[Job] = []
    waiting = [line for line in lines if line.state in _KINDS]
    for line in sorted(
        waiting,
        key=lambda line: (
            line.item.status == S.QUEUED and line.paused,
            order_status.OPERATOR_ORDER.index(line.state),
            _urgency(line),
        ),
    ):
        kind = _KINDS[line.state]
        whole = next((job for job in found if job.kind == kind), None)
        if kind in ("refund", "unpaid") and whole is not None:
            whole.lines.append(line)
        else:
            stopped = kind == "deliver" and not can_deliver(line.item, holiday_open)
            found.append(Job(kind, [line], stopped))
    return found


def _url(name: str, *args: Any, back: str) -> str:
    return with_return_to(reverse(f"admin:orders_order_{name}", args=args), back)


def order_url(order_id: int, back: str, *, item: int | None = None, answer: str = "") -> str:
    """The order's page, open at the product the operator came for when one is named."""
    asked = {name: value for name, value in (("item", item), ("answer", answer)) if value}
    page = reverse("admin:orders_order_change", args=[order_id])
    return with_return_to(f"{page}?{urlencode(asked)}" if asked else page, back)


def row_action(step: Step | None, order_id: int, rights: Rights, back: str) -> Action:
    """The control at the end of a list row: the order's page, open at this row's work."""
    label = ""
    if step is not None:
        label = {
            "late": gettext("تحویل") if rights.act else "",
            "queued": gettext("تحویل") if rights.act else "",
            "replacement": gettext("رسیدگی به تعویض") if rights.act else "",
            "refund_owed": gettext("ثبت واریز") if rights.execute_refunds else "",
            "awaiting_input": gettext("پیگیری اطلاعات") if rights.act else "",
            "unpaid": gettext("پیگیری پرداخت") if rights.record_payment else "",
        }.get(step.state, "")
    if step is None or not label:
        return Action(gettext("مشاهده"), order_url(order_id, back), quiet=True)
    return Action(label, order_url(order_id, back, item=step.line.item.pk))


def undo_payment_action(order_id: int, payment_id: int, back: str) -> Action:
    return Action(
        gettext("لغو ثبت پرداخت"),
        _url("undo_payment", order_id, payment_id, back=back),
        danger=True,
    )


def return_transfer_action(order_id: int, refund_id: int, back: str) -> Action:
    return Action(
        gettext("ثبت برگشت واریز"), _url("return_transfer", order_id, refund_id, back=back)
    )


_NO_RIGHT = _("حساب شما اجازه‌ی این کار را ندارد. به مدیر فروشگاه خبر بدهید.")


def _names(line: Line) -> dict[str, str]:
    # Isolated, or «۱ ماهه» after a Latin name joins its left-to-right run.
    return {"product": f"\u2068{line.product}\u2069", "plan": f"\u2068{line.plan}\u2069"}


def ready_questions(item: OrderItem) -> list[str]:
    """What is usually wrong with the details, ready to send. The customer reads it as it is, so
    these are Persian in an English panel too."""
    return {
        "email": ["این جیمیل را پیدا نکردیم.", "این جیمیل قبلاً عضو گروه دیگری است."],
        "username": ["این نام کاربری را پیدا نکردیم."],
    }.get(item.product_snapshot.get("input_type", ""), [])


def work_panel(job: Job, rights: Rights, *, can_pay: bool) -> Panel:
    """What the open work is, in words, and what has to be known before it is done."""
    line, item = job.line, job.line.item
    if job.kind == "deliver":
        title = gettext("تحویل %(product)s، %(plan)s") % _names(line)
        if not rights.act:
            return Panel(title, str(_NO_RIGHT))
        if job.stopped:
            return Panel(
                title,
                gettext("در تعطیلی فروشگاه، مهلت تحویل متوقف است. فعلاً لازم نیست کاری کنید."),
            )
        if line.paused:
            return Panel(
                title,
                gettext("در تعطیلی فروشگاه، مهلت تحویل متوقف است.")
                + " "
                + gettext("اگر محصول آماده است، همین حالا هم می‌توانید تحویلش بدهید."),
            )
        return Panel(title)
    if job.kind == "replace":
        return Panel(
            gettext("درخواست تعویض %(product)s، %(plan)s") % _names(line),
            (
                gettext(
                    "توضیح مشتری را بخوانید. بعد یا محصول جدید بدهید، یا درخواست را رد کنید و"
                    " دلیلش را برای مشتری بنویسید."
                )
                if rights.act
                else str(_NO_RIGHT)
            ),
        )
    if job.kind == "refund":
        if not rights.see_refunds:
            return Panel(pgettext("one order", "واریز بازپرداخت"), str(_NO_RIGHT))
        return Panel(
            gettext("واریز بازپرداخت %(owed)s") % {"owed": panel_toman(job.owed)},
            (
                gettext(
                    "مشتری شماره‌ی کارت یا شبا و شناسه‌ی پشتیبانی‌اش را در تلگرام می‌فرستد. اول"
                    " شناسه را بررسی کنید، بعد مبلغ را واریز کنید و مشخصاتش را بنویسید."
                )
                if rights.execute_refunds
                else gettext("این مبلغ هنوز به مشتری برنگشته است.") + " " + str(_NO_RIGHT)
            ),
        )
    if job.kind == "waiting":
        if can_submit_customer_input(item):
            # The customer has a form on the order page, and sending it resumes the clock.
            text = gettext(
                "مشتری می‌تواند اطلاعات را در صفحه‌ی سفارشش بنویسد. اگر در تلگرام فرستاد، خودتان"
                " دریافتش را ثبت کنید تا مهلت تحویل ادامه پیدا کند."
            )
        elif item.due_at is None:
            text = gettext(
                "اطلاعات فعال‌سازی را در تلگرام از مشتری بگیرید و دریافتش را ثبت کنید تا مهلت"
                " تحویل شروع شود."
            )
        else:
            text = gettext(
                "اطلاعات فعال‌سازی را در تلگرام از مشتری بگیرید و دریافتش را ثبت کنید تا مهلت"
                " تحویل از همان‌جا ادامه پیدا کند."
            )
        return Panel(
            gettext("گرفتن اطلاعات فعال‌سازی %(product)s از مشتری") % _names(line),
            text if rights.act else str(_NO_RIGHT),
        )
    text = gettext(
        "مشتری تا %(moment)s فرصت پرداخت دارد. اگر پرداخت نکند، سفارش خودکار لغو می‌شود."
    ) % {"moment": panel_moment(line.deadline) if line.deadline else ""}
    if rights.record_payment and not can_pay:
        text += " " + gettext(
            "فعلاً نمی‌توانید پرداخت ثبت کنید. یا پرداخت دیگری در جریان است، یا "
            "اطلاعات فعال‌سازی کامل نیست."
        )
    return Panel(gettext("در انتظار پرداخت مشتری"), text)


def _past_payment(can_pay: bool) -> Panel:
    """The check that cancels an unpaid order acts on it next, unless money that came late is
    recorded first. While nothing runs the check, the page says what that means for this order;
    the line above it says how to start it."""
    check = expiry_check(timezone.now())
    if check.program_off:
        text = gettext(
            "لغو خودکار سفارش‌ها فعلاً انجام نمی‌شود، برای همین این سفارش لغو نشده و "
            "موجودی‌اش آزاد نشده است."
        )
    elif check.stale:
        text = gettext(
            "لغو خودکار سفارش‌های پرداخت‌نشده خطا داده است، برای همین این سفارش لغو "
            "نشده و موجودی‌اش آزاد نشده است. متن خطا در گزارش خطاهای سرور است."
        )
    else:
        text = gettext("لازم نیست کاری کنید. سفارش تا چند دقیقه‌ی دیگر خودکار لغو می‌شود.")
    if can_pay:
        text += " " + gettext("اگر پولش به حساب رسیده است، پرداخت را ثبت کنید.")
    return Panel(gettext("مهلت پرداخت این سفارش تمام شده است"), text, done=True)


def closing_panel(
    lines: list[Line],
    rights: Rights,
    back: str,
    *,
    can_pay: bool,
    money: Sequence[UnmatchedMoney],
) -> Panel:
    """An order that asks nothing of the operator still says why, and what may come later.
    `can_pay` says money that arrived after the deadline can still be recorded on it. `money` is
    what the list of unmatched money still holds open for it, so the shop owes it."""
    states = {line.state for line in lines}
    left, settle = "", []
    if money and rights.record_payment:
        left = gettext(
            "%(total)s برای این سفارش به حساب رسیده که هنوز بلاتکلیف است و بدهی فروشگاه حساب می‌شود."
        ) % {"total": panel_toman(sum(row.amount for row in money))}
        page = order_url(cast(int, money[0].order_id), back)
        settle = [
            Action(
                gettext("تعیین تکلیف پول"),
                _url("close_unmatched", money[0].pk, back=page),
                primary=True,
            )
        ]
    elif money:
        left = gettext("برای این سفارش پولی به حساب رسیده که باید تکلیفش مشخص شود.")
        left += f" {_NO_RIGHT}"
    nothing = left or gettext("کاری نمانده است.")
    if "delivered" in states:
        return Panel(gettext("این سفارش تحویل داده شده است"), nothing, settle, done=not money)
    if "refunded" in states:
        return Panel(gettext("مبلغ این سفارش برگشت داده شده است"), nothing, settle, done=not money)
    if any(line.item.status == S.PENDING_PAYMENT for line in lines):
        return _past_payment(can_pay)
    if states:
        text = left or gettext("لازم نیست کاری کنید و پولی به مشتری بدهکار نیستید.")
        if can_pay:
            text += " " + gettext(
                "اگر پولش به حساب رسیده است، پرداخت را ثبت کنید تا سفارش دوباره باز شود."
            )
        return Panel(gettext("این سفارش لغو شده است"), text, settle, done=not money)
    return Panel(gettext("این سفارش محصولی ندارد"), gettext("لازم نیست کاری کنید."), done=True)


def can_deliver(item: OrderItem, holiday_open: bool) -> bool:
    """The rule deliver_item keeps (holiday.clock_allows_delivery): a stopped clock belongs to
    a holiday and may still be delivered while it is open. One lookup serves a whole order."""
    return item.status == S.QUEUED and (item.sla_paused_at is None or holiday_open)
