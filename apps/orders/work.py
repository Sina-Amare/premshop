"""One line for each job that is waiting, for the panel's first page and the order report.

The counts come from `queue_overview`; this module turns them into sentences. A state that is
only a sharper case of another (an order past its deadline is still an order to deliver) is a
remark on that line, not a line of its own, so no order is counted twice.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Count, Exists, Min, OuterRef, Sum
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from apps.core import workers
from apps.core.formatting import panel_moment, panel_toman, to_panel_digits
from apps.orders.models import Order, OrderItem, UnpaidExpirySweep
from apps.payments.models import UnmatchedMoney

# The check runs every minute, so three missed runs are no longer a slow one.
EXPIRY_CHECK_LIMIT = timedelta(minutes=3)


@dataclass(frozen=True)
class Job:
    """What is waiting, how much of it, and the page that holds exactly that work."""

    key: str
    # None where there is nothing to count: something of the shop's own has stopped.
    count: int | None
    # Follows the count: «۶» + «سفارش در صف تحویل».
    text: str
    # The word on the line's far side: what the operator will do there.
    action: str
    url: str
    # One of the panel's five status tones.
    tone: str
    # A sharper fact about part of the count, shown as a red pill.
    alarm: str = ""
    # A quiet fact that helps to decide what comes first.
    note: str = ""

    @property
    def is_urgent(self) -> bool:
        return bool(self.alarm) or self.tone == "problem"


def by_urgency(jobs: Iterable[Job]) -> list[Job]:
    """What already went wrong first; the rest keeps the order the caller gave it."""
    return sorted(jobs, key=lambda job: not job.is_urgent)


def nearest_deadline() -> datetime | None:
    """The next delivery deadline that is still running, None while nothing is queued."""
    row = OrderItem.objects.filter(
        status=OrderItem.Status.QUEUED, sla_paused_at__isnull=True
    ).aggregate(next=Min("due_at"))
    return row["next"]


@dataclass(frozen=True)
class ExpiryCheck:
    """Whether unpaid orders are still cancelled on time. While they are not, each keeps the
    stock it holds, so the orders page and the panel's first page both say so."""

    last_success_at: datetime | None
    # Unpaid orders past their time that nothing has cancelled yet.
    backlog: int
    stale: bool
    # Why it is stale: the program that runs the check is off, so nothing else it does is done
    # either. Otherwise the program runs and the check itself fails.
    program_off: bool


def expiry_check(at: datetime) -> ExpiryCheck:
    last = UnpaidExpirySweep.objects.filter(pk=1).values_list("last_success_at", flat=True).first()
    pending = OrderItem.objects.filter(
        order_id=OuterRef("pk"), status=OrderItem.Status.PENDING_PAYMENT
    )
    overdue = last is None or at - last > EXPIRY_CHECK_LIMIT
    program_off = overdue and workers.is_off(workers.ORDERS, at=at)
    return ExpiryCheck(
        last_success_at=last,
        backlog=Order.objects.filter(unpaid_expires_at__lte=at).filter(Exists(pending)).count(),
        stale=program_off or (overdue and not workers.is_warming_up(workers.ORDERS, at=at)),
        program_off=program_off,
    )


def stopped_jobs(user: Any, expiry: ExpiryCheck, *, suppliers_off: bool = False) -> list[Job]:
    """What the server itself has stopped doing. It comes before any other work, or stock stays
    held and buyers hear nothing for days unseen.

    One line for the background programs, whichever is off: nothing is wrong with the shop, and
    the line leads to where they are started. A check that fails while its program runs is a
    fault, and has a line of its own.
    """
    unpaid_url = f"{reverse('admin:orders_order_changelist')}?tab=unpaid"
    jobs = []
    if expiry.program_off or suppliers_off:
        start_url = workers.start_url(user)
        if not expiry.program_off:
            text = _("به‌روزرسانی تأمین‌کننده‌ها کار نمی‌کند")
            note = _("قیمت و موجودی پیشنهادها به‌روز نمی‌شود")
        else:
            text = _("کارهای خودکار فروشگاه انجام نمی‌شود")
            note = (
                _("پیام‌های سفارش، لغو سفارش‌های پرداخت‌نشده و به‌روزرسانی تأمین‌کننده‌ها")
                if suppliers_off
                else _("پیام‌های سفارش و لغو سفارش‌های پرداخت‌نشده")
            )
        jobs.append(
            Job(
                key="stopped",
                count=None,
                text=text,
                action=_("راهنمای روشن کردن") if start_url else _("بررسی"),
                url=start_url or unpaid_url,
                tone="problem",
                note=note,
            )
        )
    if expiry.stale and not expiry.program_off:
        waiting = ngettext(
            "مهلت پرداخت %(count)s سفارش گذشته، ولی هنوز لغو نشده است",
            "مهلت پرداخت %(count)s سفارش گذشته، ولی هنوز لغو نشده است",
            expiry.backlog,
        ) % {"count": to_panel_digits(expiry.backlog)}
        jobs.append(
            Job(
                key="expiry",
                count=None,
                text=_("لغو خودکار سفارش‌های پرداخت‌نشده از کار افتاده است"),
                action=_("بررسی"),
                url=unpaid_url,
                tone="problem",
                note=waiting if expiry.backlog else "",
            )
        )
    return jobs


def unmatched_job() -> Job | None:
    """Money in the account that is no order's payment: the shop owes it to someone."""
    waiting = UnmatchedMoney.objects.filter(status=UnmatchedMoney.Status.OPEN).aggregate(
        count=Count("pk"), total=Sum("amount")
    )
    if not waiting["count"]:
        return None
    return Job(
        key="unmatched",
        count=waiting["count"],
        text=ngettext("پول بلاتکلیف در حساب", "پول بلاتکلیف در حساب", waiting["count"]),
        action=_("تعیین تکلیف"),
        url=reverse("admin:orders_order_unmatched"),
        tone="attention",
        note=_("جمعاً %(total)s") % {"total": panel_toman(waiting["total"])},
    )


def order_jobs(tiles: Iterable[Mapping[str, Any]]) -> list[Job]:
    """The order work of `queue_overview`, most pressing first, without the empty queues."""
    found = {tile["key"]: tile for tile in tiles}

    def count(key: str) -> int:
        return int(found[key]["count"]) if key in found else 0

    late, stale = count("late"), count("stale")
    note = ""
    if count("queued") and not late:
        deadline = nearest_deadline()
        if deadline is not None:
            note = _("نزدیک‌ترین مهلت تحویل: %(when)s") % {"when": panel_moment(deadline)}
    lines = [
        (
            "queued",
            ngettext("سفارش در صف تحویل", "سفارش در صف تحویل", count("queued")),
            _("تحویل"),
            ngettext("%(count)s سفارش دیر شده", "%(count)s سفارش دیر شده", late)
            % {"count": to_panel_digits(late)},
            late,
            note,
        ),
        (
            "claims",
            ngettext("سفارش با درخواست تعویض", "سفارش با درخواست تعویض", count("claims")),
            _("بررسی"),
            "",
            0,
            "",
        ),
        (
            "refunds",
            ngettext(
                "سفارش منتظر واریز بازپرداخت",
                "سفارش منتظر واریز بازپرداخت",
                count("refunds"),
            ),
            _("ثبت واریز"),
            "",
            0,
            "",
        ),
        (
            "waiting",
            ngettext("سفارش منتظر اطلاعات مشتری", "سفارش منتظر اطلاعات مشتری", count("waiting")),
            _("پیگیری"),
            ngettext(
                "%(count)s سفارش بیش از ۷ روز منتظر مانده",
                "%(count)s سفارش بیش از ۷ روز منتظر مانده",
                stale,
            )
            % {"count": to_panel_digits(stale)},
            stale,
            "",
        ),
        (
            "unpaid",
            ngettext("سفارش در انتظار پرداخت", "سفارش در انتظار پرداخت", count("unpaid")),
            _("مشاهده"),
            "",
            0,
            "",
        ),
    ]
    return by_urgency(
        Job(
            key=key,
            count=count(key),
            text=text,
            action=action,
            url=found[key]["url"],
            tone=found[key]["tone"],
            alarm=alarm if alarmed else "",
            note=quiet,
        )
        for key, text, action, alarm, alarmed, quiet in lines
        if count(key)
    )
