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

from django.db.models import Exists, Min, OuterRef
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from apps.core.formatting import panel_moment, to_panel_digits
from apps.orders.models import Order, OrderItem, UnpaidExpirySweep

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

    @property
    def job(self) -> Job:
        waiting = ngettext(
            "%(count)s سفارش پس از مهلت پرداخت باز مانده است",
            "%(count)s سفارش پس از مهلت پرداخت باز مانده است",
            self.backlog,
        ) % {"count": to_panel_digits(self.backlog)}
        return Job(
            key="expiry",
            count=None,
            text=_("لغو خودکار سفارش‌های پرداخت‌نشده کار نمی‌کند"),
            action=_("بررسی"),
            url=f"{reverse('admin:orders_order_changelist')}?tab=unpaid",
            tone="problem",
            note=waiting if self.backlog else "",
        )


def expiry_check(at: datetime) -> ExpiryCheck:
    last = UnpaidExpirySweep.objects.filter(pk=1).values_list("last_success_at", flat=True).first()
    pending = OrderItem.objects.filter(
        order_id=OuterRef("pk"), status=OrderItem.Status.PENDING_PAYMENT
    )
    return ExpiryCheck(
        last_success_at=last,
        backlog=Order.objects.filter(unpaid_expires_at__lte=at).filter(Exists(pending)).count(),
        stale=last is None or at - last > EXPIRY_CHECK_LIMIT,
    )


def order_jobs(tiles: Iterable[Mapping[str, Any]], expiry: ExpiryCheck | None = None) -> list[Job]:
    """The order work of `queue_overview`, most pressing first, without the empty queues. The
    server's own failure comes before all of it, or stock stays held for days unseen."""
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
                "سفارش با بازپرداخت در انتظار واریز",
                "سفارش با بازپرداخت در انتظار واریز",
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
                "%(count)s سفارش بیش از ۷ روز منتظر",
                "%(count)s سفارش بیش از ۷ روز منتظر",
                stale,
            )
            % {"count": to_panel_digits(stale)},
            stale,
            "",
        ),
        (
            "unpaid",
            ngettext("سفارش منتظر پرداخت", "سفارش منتظر پرداخت", count("unpaid")),
            _("مشاهده"),
            "",
            0,
            "",
        ),
    ]
    jobs = by_urgency(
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
    return [expiry.job, *jobs] if expiry is not None and expiry.stale else jobs
