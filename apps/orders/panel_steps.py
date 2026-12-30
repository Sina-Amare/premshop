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

from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, pgettext
from django.utils.translation import gettext_lazy as _

from apps.core.formatting import panel_jalali, panel_moment, panel_toman, to_panel_digits
from apps.core.panel_links import with_return_to
from apps.orders import status as order_status
from apps.orders.models import Order, OrderItem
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
    def elsewhere(self) -> Line | None:
        """The product the next step is about, when the open tab does not show it."""
        if self.step is None or self.step.line.item.pk in {line.item.pk for line in self.shown}:
            return None
        return self.step.line


@dataclass(frozen=True)
class Action:
    label: str
    url: str
    post: bool = False
    primary: bool = False
    danger: bool = False
    event_id: int | None = None
    external: bool = False
    # What the control does to the customer or the deadline, where a press cannot be undone.
    note: str = ""
    # The data attribute that marks a control revealing a secret.
    hook: str = ""
    # Nothing waits on this order: the list shows a plain link instead of a button.
    quiet: bool = False


@dataclass(frozen=True)
class Panel:
    """The top of the order page: what is going on, what to do, and its controls."""

    title: str
    text: str
    line: Line | None = None
    actions: list[Action] = field(default_factory=list)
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


def item_line(item: OrderItem, unpaid_until: datetime, at: datetime, *, sees_refunds: bool) -> Line:
    refund = getattr(item, "refund", None)
    state = order_status.item_state(item, refund, unpaid_until, at)
    # A late product is still queued, but «دیر شده» is the word that says what to do.
    label = gettext("دیر شده") if state == "late" else str(item.get_status_display())
    facts: dict[str, Any] = {}
    if item.status == S.PENDING_PAYMENT:
        facts = {
            "clock": time_left(unpaid_until, at),
            "kind": _nearness(unpaid_until, at),
            "deadline": unpaid_until,
        }
    elif item.status == S.AWAITING_INPUT:
        if item.sla_paused_at is not None and item.due_at is not None:
            stopped = time_left(item.due_at, item.sla_paused_at)
            facts = {
                "clock": gettext("مهلت تحویل متوقف است، %(time)s") % {"time": stopped},
                "kind": "paused",
            }
        elif item.input_requested_at is not None:
            facts["clock"] = _since(item.input_requested_at, at)
        if item.input_requested_at is not None:
            facts["cancel_on"] = input_timeout_day(item, timezone.localdate(at))
            facts["stale"] = item.input_requested_at < input_escalation_cutoff(at)
    elif item.status == S.QUEUED:
        if item.due_at is None:
            facts["clock"] = gettext("مهلت ثبت نشده است")
        elif item.sla_paused_at is not None:
            stopped = time_left(item.due_at, item.sla_paused_at)
            facts = {
                "clock": gettext("متوقف در تعطیلی، %(time)s") % {"time": stopped},
                "kind": "paused",
            }
        else:
            facts = {
                "clock": time_left(item.due_at, at),
                "kind": _nearness(item.due_at, at),
                "deadline": item.due_at,
            }
    elif item.status == S.REPLACEMENT_REQUESTED:
        claimed = getattr(item, "claimed_at", None)
        if claimed is not None:
            facts["clock"] = _since(claimed, at)
    elif state == "refund_owed" and refund is not None:
        # Whoever may not see refunds still has to know that money waits, only not how much.
        facts["clock"] = (
            gettext("بازپرداخت %(amount)s در انتظار واریز") % {"amount": panel_toman(refund.amount)}
            if sees_refunds
            else pgettext("one order", "بازپرداخت در انتظار واریز")
        )
        facts["kind"] = "soon"
    return Line(
        item=item, state=state, label=label, tone=order_status.panel_tone(item, state), **facts
    )


def _urgency(line: Line) -> tuple[bool, float, int]:
    moment = line.item.input_requested_at if line.state == "awaiting_input" else line.item.due_at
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


def _url(name: str, *args: Any, back: str) -> str:
    return with_return_to(reverse(f"admin:orders_order_{name}", args=args), back)


def order_url(order_id: int, back: str) -> str:
    return _url("change", order_id, back=back)


def deliver_url(item: OrderItem, back: str) -> str:
    return _url("deliver", item.order_id, item.pk, back=back)


def row_action(step: Step | None, order_id: int, rights: Rights, back: str) -> Action:
    """The control at the end of a list row: the work itself where one page does it, else the
    order page, which explains what to wait for."""
    page = order_url(order_id, back)
    if step is None:
        return Action(gettext("مشاهده"), page, quiet=True)
    if step.state in ("late", "queued") and rights.act:
        return Action(gettext("تحویل"), deliver_url(step.line.item, back))
    if step.state == "replacement" and rights.act:
        return Action(gettext("رسیدگی به تعویض"), deliver_url(step.line.item, back))
    if step.state == "refund_owed" and rights.execute_refunds:
        return Action(gettext("ثبت واریز"), _url("execute_refunds", order_id, back=back))
    if step.state == "awaiting_input" and rights.act:
        return Action(gettext("پیگیری اطلاعات"), page)
    if step.state == "unpaid" and rights.record_payment:
        return Action(gettext("پیگیری پرداخت"), page)
    return Action(gettext("مشاهده"), page, quiet=True)


def refund_action(order_id: int, back: str, *, primary: bool = False) -> Action:
    """Records the transfer of what the order owes: the top panel's own control when the
    refund comes first, and a plain one beside the owed amount when other work does."""
    return Action(
        gettext("ثبت واریز بازپرداخت"),
        _url("execute_refunds", order_id, back=back),
        primary=primary,
    )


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


def _payment_action(order_id: int, back: str, *, primary: bool = False) -> Action:
    return Action(
        gettext("ثبت پرداخت خارج از درگاه"),
        _url("record_manual_payment", order_id, back=back),
        primary=primary,
    )


_NO_RIGHT = _("حساب شما اجازه‌ی این کار را ندارد. به مدیر فروشگاه خبر بدهید.")


def _names(line: Line) -> dict[str, str]:
    # Isolated, or «۱ ماهه» after a Latin name joins its left-to-right run.
    return {"product": f"\u2068{line.product}\u2069", "plan": f"\u2068{line.plan}\u2069"}


def step_panel(
    step: Step | None,
    lines: list[Line],
    order_id: int,
    rights: Rights,
    back: str,
    *,
    can_pay: bool,
    holiday_open: bool,
    event_ids: dict[int, int],
    telegram: str,
    money: Sequence[UnmatchedMoney],
) -> Panel:
    """The next step in words, with the control that does it and why one is missing."""
    if step is None:
        return _closing(
            lines,
            rights,
            back,
            holiday_open,
            [_payment_action(order_id, back)] if rights.record_payment and can_pay else [],
            money,
        )
    line, item = step.line, step.line.item
    chat = (
        [Action(gettext("پیام در تلگرام"), f"https://t.me/{telegram}", external=True)]
        if telegram
        else []
    )
    if step.state in ("late", "queued"):
        text = (
            gettext(
                "اول اطلاعات مشتری را ببینید و محصول را تهیه کنید. بعد اطلاعات تحویل را ثبت کنید"
                " تا مشتری آن را در صفحه‌ی سفارشش ببیند."
            )
            if item.product_snapshot.get("requires_customer_input")
            else gettext(
                "محصول را تهیه کنید و اطلاعات تحویل را ثبت کنید تا مشتری آن را در صفحه‌ی سفارشش"
                " ببیند."
            )
        )
        return Panel(
            gettext("تحویل %(product)s، %(plan)s") % _names(line),
            text if rights.act else str(_NO_RIGHT),
            line,
            [Action(gettext("تحویل"), deliver_url(item, back), primary=True)] if rights.act else [],
        )
    if step.state == "replacement":
        return Panel(
            gettext("رسیدگی به درخواست تعویض %(product)s") % _names(line),
            (
                gettext(
                    "دلیل مشتری را بخوانید. بعد یا محصول جدید بدهید، یا دلیلش را "
                    "بنویسید و درخواست را رد کنید."
                )
                if rights.act
                else str(_NO_RIGHT)
            ),
            line,
            (
                [Action(gettext("رسیدگی به تعویض"), deliver_url(item, back), primary=True)]
                if rights.act
                else []
            ),
        )
    if step.state == "refund_owed" and not rights.see_refunds:
        return Panel(pgettext("one order", "واریز بازپرداخت"), str(_NO_RIGHT), line)
    if step.state == "refund_owed":
        return Panel(
            gettext("واریز بازپرداخت %(owed)s") % {"owed": panel_toman(step.owed)},
            (
                gettext(
                    "مشتری شماره‌ی کارت یا شبا و شناسه‌ی پشتیبانی‌اش را در تلگرام "
                    "می‌فرستد. اول مطمئن شوید شناسه برای همین سفارش است. بعد مبلغ را "
                    "واریز کنید و شماره‌ی پیگیری بانک را ثبت کنید."
                )
                if rights.execute_refunds
                else gettext("این مبلغ هنوز به مشتری برنگشته است.") + " " + str(_NO_RIGHT)
            ),
            line,
            (
                [
                    refund_action(order_id, back, primary=True),
                    # The page's own check of an identifier, closed further down.
                    Action(gettext("بررسی شناسه‌ی پشتیبانی"), "#support-token"),
                    *chat,
                ]
                if rights.execute_refunds
                else []
            ),
        )
    if step.state == "awaiting_input":
        if can_submit_customer_input(item):
            # The customer has a form on the order page, and sending it resumes the clock.
            text = gettext(
                "مشتری می‌تواند اطلاعات را در صفحه‌ی سفارشش بنویسد تا مهلت تحویل "
                "ادامه پیدا کند. اگر در تلگرام فرستاد، خودتان «ثبت دریافت اطلاعات» "
                "را بزنید."
            )
        elif item.due_at is None:
            text = gettext(
                "اطلاعات فعال‌سازی را در تلگرام از مشتری بگیرید. وقتی رسید، «ثبت "
                "دریافت اطلاعات» را بزنید تا مهلت تحویل شروع شود."
            )
        else:
            text = gettext(
                "اطلاعات فعال‌سازی را در تلگرام از مشتری بگیرید. وقتی رسید، «ثبت "
                "دریافت اطلاعات» را بزنید تا مهلت تحویل از همان‌جا ادامه پیدا کند."
            )
        if line.cancel_on is not None:
            text += " " + gettext(
                "اگر تا %(day)s دریافت اطلاعات ثبت نشود، خرید این محصول خودکار لغو می‌شود."
            ) % {"day": panel_jalali(line.cancel_on)}
        return Panel(
            gettext("گرفتن اطلاعات فعال‌سازی از مشتری"),
            text if rights.act else str(_NO_RIGHT),
            line,
            [receive_action(item, event_ids, back, primary=True), *chat] if rights.act else chat,
        )
    text = gettext(
        "مشتری تا %(moment)s فرصت پرداخت دارد. اگر پرداخت نکند، سفارش خودکار لغو می‌شود."
    ) % {"moment": panel_moment(line.deadline) if line.deadline else ""}
    actions = []
    if rights.record_payment and can_pay:
        text += " " + gettext("اگر پول را خارج از درگاه گرفته‌اید، پرداخت را ثبت کنید.")
        actions.append(_payment_action(order_id, back, primary=True))
    elif rights.record_payment:
        text += " " + gettext(
            "فعلاً نمی‌توانید پرداخت ثبت کنید. یا پرداخت دیگری در جریان است، یا "
            "اطلاعات فعال‌سازی کامل نیست."
        )
    closing = (
        [Action(gettext("لغو سفارش"), _url("cancel_unpaid", order_id, back=back), danger=True)]
        if rights.act
        else []
    )
    return Panel(gettext("منتظر پرداخت مشتری"), text, line, [*actions, *chat, *closing])


def receive_action(
    item: OrderItem, event_ids: dict[int, int], back: str, *, primary: bool = False
) -> Action:
    action = "receive" if item.due_at is None else "resume"
    return Action(
        gettext("ثبت دریافت اطلاعات"),
        _url("input_action", item.order_id, item.pk, action, back=back),
        post=True,
        primary=primary,
        event_id=event_ids.get(item.pk),
    )


@dataclass(frozen=True)
class Section:
    """One product on the order page: its facts, its controls, and the rarer ones apart."""

    line: Line
    number: int
    needs_input: bool
    actions: list[Action]
    more: list[Action]
    warranty_end: date | None


def _stopped(lines: Iterable[Line]) -> Line | None:
    """The product a holiday holds, which the page's first lines speak of when nothing waits."""
    return next((line for line in lines if line.state in ("queued", "late") and line.paused), None)


def item_sections(
    lines: list[Line],
    step: Step | None,
    rights: Rights,
    back: str,
    *,
    numbers: dict[int, int],
    holiday_open: bool,
    event_ids: dict[int, int],
) -> list[Section]:
    # The product the page's first lines are about has its control there, so not here again.
    first = step.line if step is not None else _stopped(lines)
    top = first.item.pk if first is not None else None
    return [
        _section(line, line.item.pk == top, rights, back, numbers, holiday_open, event_ids)
        for line in lines
    ]


def _section(
    line: Line,
    is_top: bool,
    rights: Rights,
    back: str,
    numbers: dict[int, int],
    holiday_open: bool,
    event_ids: dict[int, int],
) -> Section:
    item = line.item
    page = deliver_url(item, back)
    needs_input = bool(item.product_snapshot.get("requires_customer_input"))
    actions, more = [], []
    if needs_input:
        actions.append(
            Action(
                gettext("نمایش اطلاعات مشتری"),
                _url("reveal_customer_input", item.order_id, item.pk, back=back),
                post=True,
                hook="customer-input-reveal",
            )
        )
    if item.delivered_at is not None:
        actions.append(
            Action(
                gettext("نمایش اطلاعات تحویل"),
                _url("reveal_delivery", item.order_id, item.pk, back=back),
                post=True,
                hook="delivery-reveal",
            )
        )
    # The product the page's first lines are about has its own control there.
    if rights.act and not is_top:
        if can_deliver(item, holiday_open):
            actions.append(Action(gettext("تحویل"), page))
        elif item.status == S.AWAITING_INPUT:
            actions.append(receive_action(item, event_ids, back))
        elif item.status == S.REPLACEMENT_REQUESTED:
            actions.append(Action(gettext("رسیدگی به تعویض"), page))
    if rights.act and item.status == S.DELIVERED:
        actions.append(Action(gettext("درخواست تعویض"), page))
    if rights.act and item.status == S.QUEUED:
        more.append(
            Action(
                gettext("درخواست اطلاعات از مشتری"),
                _url("input_action", item.order_id, item.pk, "request", back=back),
                post=True,
                event_id=event_ids.get(item.pk),
                note=gettext(
                    "مهلت تحویل متوقف می‌شود و اگر ایمیل یا تلگرام مشتری را داشته "
                    "باشیم، به او پیام می‌دهیم. اگر تا ۲۱ روز دریافت اطلاعات ثبت "
                    "نشود، خرید خودکار لغو می‌شود."
                ),
            )
        )
        if can_deliver(item, holiday_open) and not line.paused and item.due_at is not None:
            more.append(
                Action(
                    gettext("ثبت تأخیر در تحویل"),
                    f"{page}#delay",
                    note=gettext("مهلت تحویل عقب می‌رود و مشتری زمان جدید را می‌بیند."),
                )
            )
    if rights.cancel and item.status in (S.QUEUED, S.AWAITING_INPUT, S.REPLACEMENT_REQUESTED):
        more.append(
            Action(
                gettext("لغو و بازپرداخت"),
                f"{page}#cancel",
                danger=True,
                note=gettext(
                    "برای وقتی که محصول تأمین نمی‌شود یا پول مشتری باید برگردد. مبلغ "
                    "بازپرداخت را پیش از لغو می‌بینید."
                ),
            )
        )
    return Section(
        line=line,
        number=numbers.get(item.pk, 0),
        needs_input=needs_input,
        actions=actions,
        more=more,
        warranty_end=order_status.warranty_last_day(item),
    )


def _past_payment(line: Line | None, payment: list[Action]) -> Panel:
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
    if payment:
        text += " " + gettext("اگر پول را خارج از درگاه گرفته‌اید، پرداخت را ثبت کنید.")
    return Panel(gettext("مهلت پرداخت این سفارش تمام شده است"), text, line, payment, done=True)


def _closing(
    lines: list[Line],
    rights: Rights,
    back: str,
    holiday_open: bool,
    payment: list[Action],
    money: Sequence[UnmatchedMoney],
) -> Panel:
    """An order that asks nothing of the operator still says why, and what may come later.
    `payment` records money that arrived after the deadline, on an order that can still take it.
    `money` is what the list of unmatched money still holds open for it, so the shop owes it."""
    states = {line.state for line in lines}
    line = _stopped(lines)
    if line is not None:
        text = gettext("در تعطیلی فروشگاه، مهلت تحویل متوقف است. فعلاً لازم نیست کاری کنید.")
        actions = []
        if rights.act and can_deliver(line.item, holiday_open):
            text += " " + gettext("اگر محصول آماده است، همین حالا هم می‌توانید تحویلش بدهید.")
            actions = [Action(gettext("تحویل"), deliver_url(line.item, back))]
        return Panel(gettext("متوقف تا پایان تعطیلی"), text, line, actions)
    first = lines[0] if len(lines) == 1 else None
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
    if "delivered" in states:
        text = left or gettext("کاری نمانده است.")
        text += " " + gettext(
            "اگر مشتری مشکلی گزارش کرد یا اطلاعات ورود را اشتباه فرستاده‌اید، برای همان محصول "
            "درخواست تعویض ثبت کنید و اطلاعات درست را بدهید."
        )
        return Panel(gettext("این سفارش تحویل داده شده است"), text, first, settle, done=not money)
    if "refunded" in states:
        return Panel(
            gettext("مبلغ این سفارش برگشت داده شده است"),
            left or gettext("کاری نمانده است."),
            first,
            settle,
            done=not money,
        )
    if any(line.item.status == S.PENDING_PAYMENT for line in lines):
        return _past_payment(first, payment)
    if states:
        text = left or gettext("لازم نیست کاری کنید و پولی به مشتری بدهکار نیستید.")
        if payment:
            text += " " + gettext(
                "اگر پول را خارج از درگاه گرفته‌اید، پرداخت را ثبت کنید تا سفارش دوباره باز شود."
            )
        return Panel(
            gettext("این سفارش لغو شده است"), text, first, [*settle, *payment], done=not money
        )
    return Panel(
        gettext("این سفارش محصولی ندارد"), gettext("لازم نیست کاری کنید."), None, done=True
    )


def can_deliver(item: OrderItem, holiday_open: bool) -> bool:
    """The rule deliver_item keeps (holiday.clock_allows_delivery): a stopped clock belongs to
    a holiday and may still be delivered while it is open. One lookup serves a whole order."""
    return item.status == S.QUEUED and (item.sla_paused_at is None or holiday_open)
