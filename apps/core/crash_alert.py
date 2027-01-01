"""A page or a background job that crashed: the word that goes to the operator.

The server's log keeps the traceback. The message names the page, the kind of error and the
line of our own code, and never the address, a value or the error's own text: any of those can
hold what a customer typed (ADR-0007).
"""

from __future__ import annotations

import logging
import traceback
from datetime import datetime
from html import escape
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from apps.core import ratelimit
from apps.core import telegram_emoji as emoji
from apps.core.formatting import format_jalali, to_persian_digits
from apps.core.operator_alert import code_html, event_card

logger = logging.getLogger(__name__)
# One broken line can fail for every visitor, and one outage can break every page.
SAME_PLACE = ratelimit.Limit("crash:place", times=1, seconds=6 * 60 * 60)
ALL_PLACES = ratelimit.Limit("crash:all", times=5, seconds=60 * 60)


def place(error: BaseException) -> str:
    """Our own line nearest to the error, as «apps/orders/services.py:120»."""
    frames = traceback.extract_tb(error.__traceback__)
    for frame in reversed(frames):
        path = Path(frame.filename)
        if path.is_relative_to(Path(settings.BASE_DIR) / "apps"):
            return f"{path.relative_to(settings.BASE_DIR).as_posix()}:{frame.lineno}"
    return f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else ""


class TellOperator(logging.Handler):
    """On the loggers that Django and Huey write a crash to."""

    def handle(self, record: logging.LogRecord) -> bool:
        # Without logging's lock: while Redis hangs, one broken page would hold up the next.
        self.emit(record)
        return True

    def emit(self, record: logging.LogRecord) -> None:
        error = record.exc_info[1] if record.exc_info else None
        if error is None:
            return
        try:
            request = getattr(record, "request", None)
            match = getattr(request, "resolver_match", None)
            page = match.view_name if match else ""
            kind, where = type(error).__name__, place(error)
            if not ratelimit.hit(SAME_PLACE, f"{page}:{kind}:{where}"):
                return
            if not ratelimit.hit(ALL_PLACES, "shop"):
                # Nobody heard of this one, so its next crash may speak.
                ratelimit.reset(SAME_PLACE, f"{page}:{kind}:{where}")
                return
            from apps.core.tasks import tell_of_crash

            tell_of_crash(
                page=page,
                in_background=request is None,
                kind=kind,
                where=where,
                at=timezone.now(),
            )
        except Exception as failed:  # noqa: BLE001 - the page has its own answer to give
            logger.warning("crash alert not queued: %s", type(failed).__name__)


def message(*, page: str, in_background: bool, kind: str, where: str, at: datetime) -> str:
    local = timezone.localtime(at)
    when = f"{format_jalali(local)}، ساعت {to_persian_digits(local.strftime('%H:%M'))}"
    title, outcome = (
        ("یک کار خودکار با خطا متوقف شد", "این بار انجام نشد.")
        if in_background
        else ("یک صفحه‌ی سایت خطا داد", "کسی که آن را باز کرد، پیام خطا دید.")
    )
    return event_card(
        emoji.ALERT,
        title,
        [
            ("صفحه", code_html(page) if page else ""),
            ("خطا", code_html(kind)),
            ("محل", code_html(where) if where else ""),
            ("زمان", escape(when)),
        ],
        footer=f"{outcome} اگر همین خطا تکرار شود، تا ۶ ساعت دوباره خبر نمی‌دهیم.",
        raw_values=True,
    )
