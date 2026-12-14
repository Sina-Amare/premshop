"""Read the SMTP2GO account allowance without involving the SMTP send path."""

import json
import logging
from datetime import UTC, datetime
from http.client import HTTPException
from urllib.request import Request, urlopen

from django.conf import settings
from django.utils import timezone

from apps.core import email_log
from apps.core.models import MailCycleReading

logger = logging.getLogger(__name__)
URL = "https://api.smtp2go.com/v3/stats/email_cycle"


def _fetch(key: str) -> tuple[datetime, int, int]:
    request = Request(URL, data=b"{}", headers={"Content-Type": "application/json"})
    request.add_unredirected_header("X-Smtp2go-Api-Key", key)
    # The URL is fixed HTTPS, and redirects never carry the API key.
    with urlopen(request, timeout=8) as response:  # noqa: S310  # nosec B310
        data = json.loads(response.read(16384))["data"]
    start = datetime.fromisoformat(data["cycle_start"])
    used, allowance = data["cycle_used"], data["cycle_max"]
    if start.tzinfo is None or type(used) is not int or type(allowance) is not int:
        raise ValueError("Invalid cycle reading")
    if not (0 <= used <= 2_147_483_647 and 0 < allowance <= 2_147_483_647):
        raise ValueError("Invalid cycle counts")
    return start.astimezone(UTC), used, allowance


def poll() -> bool:
    key = settings.SMTP2GO_API_KEY
    if not key:
        return False
    started = timezone.now()
    try:
        start, used, allowance = _fetch(key)
    except OSError, HTTPException, ValueError, TypeError, KeyError, OverflowError:
        logger.warning("SMTP2GO cycle read failed")
        MailCycleReading.objects.create(
            started_at=started, read_at=timezone.now(), outcome=MailCycleReading.Outcome.FAILED
        )
        return False
    read_at = timezone.now()
    local_used = None
    try:
        local_used = email_log.local_count_at(started, start)
    except Exception as error:  # noqa: BLE001 — the provider reading is still useful
        email_log.accounting_error(error)
    MailCycleReading.objects.create(
        started_at=started,
        read_at=read_at,
        cycle_start=start,
        used=used,
        allowance=allowance,
        local_used=local_used,
    )
    return True
