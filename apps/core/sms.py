"""Sign-in and delivery codes by SMS, through SMS.ir.

One attempt per request, as a code email was sent: the customer's resend is the
retry, since a code that arrives minutes late is no use. A failure keeps only the
HTTP status and SMS.ir's own status number, because a reply's text can repeat the
number and the code. One with no clear answer is marked uncertain: the message may
still arrive. The API is in Iran, so it is called directly, never through a
proxy the machine may hold for Telegram.

SMS_IR_TEMPLATE_ID set: SMS.ir's `verify` call with the shop's approved template,
whose one variable is `#CODE#`. Unset: a plain message from SMS_IR_LINE_NUMBER,
which needs no template and serves until the template is approved. A delivery code
has its own template, SMS_IR_DELIVERY_TEMPLATE_ID, and never borrows the sign-in one,
whose text would tell the customer someone is signing in.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from http.client import HTTPSConnection
from typing import Any

from django.conf import settings
from django.template.loader import render_to_string
from django.utils import timezone

HOST = "api.sms.ir"
# Seconds for one whole send, since a customer's page waits for it.
TIMEOUT = 5
MAX_RESPONSE_BYTES = 65_536
# The fake backend's record, for tests: (mobile, text) per send.
outbox: list[tuple[str, str]] = []
TEMPLATE_SETTINGS = {
    "login_code": "SMS_IR_TEMPLATE_ID",
    "delivery_code": "SMS_IR_DELIVERY_TEMPLATE_ID",
}


class SmsNotSent(Exception):
    def __init__(
        self,
        status: int | None,
        provider_status: int | None = None,
        *,
        uncertain: bool = False,
    ) -> None:
        super().__init__(f"SMS not sent (HTTP {status or 'network'}, SMS.ir {provider_status})")
        self.status = status
        self.provider_status = provider_status
        self.uncertain = uncertain


def _parse_send_data(payload: Any) -> tuple[int | None, Decimal | None]:
    if not isinstance(payload, dict):
        return None, None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None, None
    message_id: int | None = None
    raw_id = data.get("messageId")
    if type(raw_id) is int and raw_id > 0:
        message_id = raw_id
    else:
        raw_ids = data.get("messageIds")
        if isinstance(raw_ids, list) and raw_ids and type(raw_ids[0]) is int and raw_ids[0] > 0:
            message_id = raw_ids[0]
    cost: Decimal | None = None
    raw_cost = data.get("cost")
    if raw_cost is not None and not isinstance(raw_cost, bool):
        try:
            parsed = Decimal(str(raw_cost))
            if parsed.is_finite() and Decimal(0) <= parsed <= Decimal("999999.99"):
                cost = parsed.quantize(Decimal("0.01"))
        except InvalidOperation:
            cost = None
    return message_id, cost


def send_code(mobile: str, code: str, *, kind: str = "login_code") -> None:
    """Send a sign-in or delivery code to an `09…` number, or raise SmsNotSent."""
    from apps.core import sms_log
    from apps.core.models import SmsAttempt

    text = render_to_string(f"sms/{kind}.txt", {"code": code}).strip()
    if settings.SMS_BACKEND == "fake":
        outbox.append((mobile, text))
        return
    if not settings.SMS_IR_API_KEY:
        raise SmsNotSent(None)
    template = getattr(settings, TEMPLATE_SETTINGS[kind])
    started_at = timezone.now()
    if template:
        mode = SmsAttempt.Mode.VERIFY
        path = "/v1/send/verify"
        body: dict[str, Any] = {
            "mobile": mobile,
            "templateId": int(template),
            "parameters": [{"name": "CODE", "value": code}],
        }
    elif not settings.SMS_IR_LINE_NUMBER:
        raise SmsNotSent(None)
    else:
        mode = SmsAttempt.Mode.BULK
        path = "/v1/send/bulk"
        body = {
            "lineNumber": int(settings.SMS_IR_LINE_NUMBER),
            "messageText": text,
            "mobiles": [mobile],
        }
    try:
        message_id, cost = _post(path, body)
    except SmsNotSent as error:
        status = SmsAttempt.Status.UNCERTAIN if error.uncertain else SmsAttempt.Status.REJECTED
        sms_log.record_attempt(
            mobile,
            kind=kind,
            mode=mode,
            status=status,
            http_status=error.status,
            provider_status=error.provider_status,
            started_at=started_at,
        )
        raise
    sms_log.record_attempt(
        mobile,
        kind=kind,
        mode=mode,
        status=SmsAttempt.Status.ACCEPTED,
        http_status=200,
        provider_status=1,
        message_id=message_id,
        cost=cost,
        started_at=started_at,
    )


def _cut(sock: socket.socket) -> None:
    with suppress(OSError):  # the other end can be gone already
        sock.shutdown(socket.SHUT_RDWR)


def _post(path: str, body: dict[str, Any]) -> tuple[int | None, Decimal | None]:
    deadline = time.monotonic() + TIMEOUT
    connection = HTTPSConnection(HOST, timeout=TIMEOUT)
    limit: threading.Timer | None = None
    try:
        connection.connect()
        if (left := deadline - time.monotonic()) <= 0:
            raise TimeoutError
        # The connection's own timeout is for each read, so an answer that drips never meets it.
        limit = threading.Timer(left, _cut, [connection.sock])
        limit.start()
        connection.request(
            "POST",
            path,
            body=json.dumps(body).encode(),
            headers={
                "X-API-KEY": settings.SMS_IR_API_KEY,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        response = connection.getresponse()
        raw = response.read(MAX_RESPONSE_BYTES)
    except Exception:  # noqa: BLE001 - socket, TLS and http.client errors; some quote the body
        # Before the request started, no message can have gone out.
        raise SmsNotSent(None, uncertain=limit is not None) from None
    finally:
        if limit is not None:
            limit.cancel()
        connection.close()
    try:
        parsed = json.loads(raw)
        status = parsed.get("status")
    except Exception:  # noqa: BLE001 - a gateway's error page, or a reply of another shape
        parsed = status = None
    if response.status == 200 and status == 1:
        return _parse_send_data(parsed)
    provider_status = status if isinstance(status, int) else None
    # A gateway's error can come after SMS.ir took the message; a 4xx or SMS.ir's own number cannot.
    refused = 400 <= response.status < 500 or provider_status not in (None, 1, response.status)
    raise SmsNotSent(response.status, provider_status, uncertain=not refused)
