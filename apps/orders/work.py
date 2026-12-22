"""One line for each job that is waiting, for the panel's first page and the order report.

The counts come from `queue_overview`; this module turns them into sentences. A state that is
only a sharper case of another (an order past its deadline is still an order to deliver) is a
remark on that line, not a line of its own, so no order is counted twice.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.db.models import Min
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from apps.core.formatting import panel_moment, to_panel_digits
from apps.orders.models import OrderItem


@dataclass(frozen=True)
class Job:
    """What is waiting, how much of it, and the page that holds exactly that work."""

    key: str
    count: int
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
