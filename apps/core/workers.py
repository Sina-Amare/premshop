"""Whether the shop's two background programs are on (`run_huey` and `run_supplier_huey`).

Order messages, unpaid orders and the suppliers' lists all wait for one of them. Each leaves
the time in the cache when it starts and with every task, and both have a task every minute,
so a page can say that a program is off instead of showing work that never moves.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from huey.signals import SIGNAL_COMPLETE, SIGNAL_ERROR, SIGNAL_EXECUTING

logger = logging.getLogger(__name__)

ORDERS = "orders"
SUPPLIERS = "suppliers"

# The tasks run every minute, so three missed runs are no longer a slow one.
SILENCE_LIMIT = timedelta(minutes=3)

# Any one of these opens the sending page, where a program that is off is started again.
SENDING_PAGE_PERMISSIONS = (
    "core.view_mailattempt",
    "core.view_smsattempt",
    "notifications.view_notification",
)


def _key(kind: str, program: str) -> str:
    # The queue is named after its database: two databases on one Redis have two sets of programs.
    return f"worker-{kind}:{settings.HUEY['name']}:{program}"


def _mark(kind: str, program: str) -> None:
    try:
        cache.set(_key(kind, program), timezone.now(), timeout=None)
    except Exception as error:  # noqa: BLE001 — a task must not fail over its own trace
        logger.warning("Worker trace not saved for %s: %s", program, type(error).__name__)


def mark_started(program: str) -> None:
    _mark("started", program)
    _mark("seen", program)


def mark_seen(program: str) -> None:
    _mark("seen", program)


def _moment(kind: str, program: str) -> datetime | None:
    moment = cache.get(_key(kind, program))
    return moment if isinstance(moment, datetime) else None


@dataclass(frozen=True)
class State:
    is_off: bool
    last_seen: datetime | None

    @property
    def is_unknown(self) -> bool:
        """The cache did not answer. The queues live beside it, so nothing moves until it does."""
        return not self.is_off and self.last_seen is None


def state(program: str, *, at: datetime | None = None) -> State:
    """Off after a while without a sign of life. A cache that cannot be read says nothing about
    the program, so nobody is sent to start one that runs."""
    try:
        seen = _moment("seen", program)
    except Exception as error:  # noqa: BLE001 — the page still has to open
        logger.warning("Worker trace not read for %s: %s", program, type(error).__name__)
        return State(is_off=False, last_seen=None)
    silent = seen is None or (at or timezone.now()) - seen > SILENCE_LIMIT
    return State(is_off=silent, last_seen=seen)


def is_off(program: str, *, at: datetime | None = None) -> bool:
    return state(program, at=at).is_off


def is_warming_up(program: str, *, at: datetime | None = None) -> bool:
    """Started moments ago: what it has not done yet is not a failure."""
    try:
        started = _moment("started", program)
    except Exception as error:  # noqa: BLE001 — the page still has to open
        logger.warning("Worker trace not read for %s: %s", program, type(error).__name__)
        return False
    return started is not None and (at or timezone.now()) - started <= SILENCE_LIMIT


def leave_traces(queue: Any, program: str) -> None:
    """Mark the program whenever its consumer starts, and starts or ends a task."""

    def started() -> None:
        mark_started(program)

    def seen(*_args: Any, **_kwargs: Any) -> None:
        mark_seen(program)

    queue.on_startup(name="worker-traces")(started)
    queue.signal(SIGNAL_EXECUTING, SIGNAL_COMPLETE, SIGNAL_ERROR)(seen)


def opens_sending_page(user: Any) -> bool:
    return any(user.has_perm(permission) for permission in SENDING_PAGE_PERMISSIONS)


def start_url(user: Any) -> str:
    """Where both programs stand and how each is started; empty for whoever may not look there."""
    if not opens_sending_page(user):
        return ""
    return f"{reverse('admin:notifications_messaging_status')}#background"
