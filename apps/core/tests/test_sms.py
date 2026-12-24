"""The SMS sender: SMS.ir's two calls, and every refusal raised without its text."""

from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from http.client import HTTPConnection
from types import SimpleNamespace

import pytest

from apps.core import sms

PHONE, CODE = "09123456789", "418305"
ACCEPTED = (200, {"status": 1, "message": "موفق", "data": {"messageId": 1, "cost": 1}})


class FakeConnection:
    calls: list[tuple[str, str, dict, dict]] = []
    reply: tuple[int, object] = ACCEPTED
    error: Exception | None = None
    unreachable: Exception | None = None
    sock = None  # the send's own limit never runs out against this one

    def __init__(self, host: str, timeout: float) -> None:
        self.host, self.timeout = host, timeout

    def connect(self) -> None:
        if FakeConnection.unreachable is not None:
            raise FakeConnection.unreachable

    def request(self, method: str, path: str, body: bytes, headers: dict) -> None:
        FakeConnection.calls.append((method, path, json.loads(body), headers))
        if FakeConnection.error is not None:
            raise FakeConnection.error

    def getresponse(self) -> SimpleNamespace:
        status, body = FakeConnection.reply
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return SimpleNamespace(status=status, read=lambda limit: raw[:limit])

    def close(self) -> None:
        pass


@pytest.fixture
def smsir(settings, monkeypatch):
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-key"
    settings.SMS_IR_TEMPLATE_ID = ""
    settings.SMS_IR_DELIVERY_TEMPLATE_ID = ""
    settings.SMS_IR_LINE_NUMBER = "500032685089846"
    FakeConnection.calls, FakeConnection.reply = [], ACCEPTED
    FakeConnection.error = FakeConnection.unreachable = None
    monkeypatch.setattr(sms, "HTTPSConnection", FakeConnection)
    return FakeConnection


def test_a_plain_message_goes_from_the_shops_line(smsir):
    sms.send_code(PHONE, CODE)

    method, path, body, headers = smsir.calls[0]
    assert (method, path) == ("POST", "/v1/send/bulk")
    assert body["lineNumber"] == 500032685089846 and body["mobiles"] == [PHONE]
    assert headers["X-API-KEY"] == "test-key"
    # Latin digits, so a phone offers to fill the code in; a Persian word first, so
    # the message lays out right to left.
    assert CODE in body["messageText"] and body["messageText"].startswith("کد ورود")


def test_an_approved_template_takes_the_code_as_its_one_parameter(smsir, settings):
    settings.SMS_IR_TEMPLATE_ID = "123456"

    sms.send_code(PHONE, CODE)

    _, path, body, _ = smsir.calls[0]
    assert path == "/v1/send/verify"
    assert body == {
        "mobile": PHONE,
        "templateId": 123456,
        "parameters": [{"name": "CODE", "value": CODE}],
    }


@pytest.mark.parametrize(
    "reply",
    [
        (401, {"status": 0, "message": f"key refused for {PHONE}"}),
        (500, b"<html>gateway error</html>"),
        (200, {"status": 0, "message": f"invalid number {PHONE} for {CODE}"}),
        (200, b"not json"),
    ],
    ids=["unauthorised", "server-error", "refused", "unreadable"],
)
def test_every_refusal_raises_without_its_text(smsir, reply):
    smsir.reply = reply

    with pytest.raises(sms.SmsNotSent) as raised:
        sms.send_code(PHONE, CODE)

    assert raised.value.status == reply[0]
    assert PHONE not in str(raised.value) and CODE not in str(raised.value)


@pytest.mark.parametrize(
    ("reply", "uncertain"),
    [
        ((400, {"status": 102, "message": "credit"}), False),
        ((401, b"<html>unauthorised</html>"), False),
        ((429, b""), False),
        ((200, {"status": 0, "message": "refused"}), False),
        ((500, {"status": 0, "message": "error"}), False),
        ((200, b"not json"), True),
        ((200, {"ok": "yes"}), True),
        ((500, b"<html>gateway error</html>"), True),
        ((502, b"<html>gateway error</html>"), True),
        ((504, {"status": 504, "title": "Gateway Timeout"}), True),
    ],
)
def test_only_a_clear_refusal_says_the_message_did_not_go(smsir, reply, uncertain):
    smsir.reply = reply

    with pytest.raises(sms.SmsNotSent) as raised:
        sms.send_code(PHONE, CODE)

    assert raised.value.uncertain is uncertain


def test_an_answer_lost_on_the_way_back_leaves_the_send_uncertain(smsir):
    smsir.error = ConnectionResetError()
    with pytest.raises(sms.SmsNotSent) as lost:
        sms.send_code(PHONE, CODE)

    smsir.unreachable = ConnectionRefusedError()
    with pytest.raises(sms.SmsNotSent) as unreachable:
        sms.send_code(PHONE, CODE)

    assert lost.value.uncertain and not unreachable.value.uncertain


@pytest.mark.parametrize("start", [b"", b"HTTP/1.1 200 OK\r\nContent-Length: 900\r\n\r\n"])
def test_an_answer_that_comes_byte_by_byte_ends_with_the_whole_calls_limit(
    smsir, monkeypatch, start
):
    """A limit for each read never ends it, and the customer's page waited for minutes."""

    def drip() -> None:
        peer, _ = server.accept()
        with peer, contextlib.suppress(OSError):
            peer.recv(65536)
            peer.sendall(start)
            for _ in range(60):
                peer.sendall(b"1")
                time.sleep(0.1)

    monkeypatch.setattr(sms, "TIMEOUT", 1)
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        monkeypatch.setattr(
            sms, "HTTPSConnection", lambda host, timeout: HTTPConnection("127.0.0.1", port, timeout)
        )
        threading.Thread(target=drip, daemon=True).start()
        began = time.monotonic()
        with pytest.raises(sms.SmsNotSent) as raised:
            sms.send_code(PHONE, CODE)
        took = time.monotonic() - began

    assert took < 3, f"the page waited {took:.1f} s"
    assert raised.value.uncertain


def test_a_line_that_opens_slowly_takes_its_time_from_the_same_limit(smsir, monkeypatch):
    """Connecting and the TLS handshake each had the whole limit to themselves."""
    monkeypatch.setattr(sms, "TIMEOUT", 1)

    class Slow(HTTPConnection):
        def connect(self) -> None:
            super().connect()
            time.sleep(0.7)  # the way there
            assert self.sock is not None
            self.sock.recv(1)  # the handshake, which nobody answers
            raise ConnectionError

    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        monkeypatch.setattr(
            sms, "HTTPSConnection", lambda host, timeout: Slow("127.0.0.1", port, timeout)
        )
        began = time.monotonic()
        with pytest.raises(sms.SmsNotSent) as raised:
            sms.send_code(PHONE, CODE)
        took = time.monotonic() - began

    assert took < 1.5, f"the page waited {took:.1f} s"
    assert not raised.value.uncertain


def test_an_answer_of_any_size_is_read_only_so_far(smsir):
    smsir.reply = (200, b" " * 1_000_000 + json.dumps(ACCEPTED[1]).encode())

    with pytest.raises(sms.SmsNotSent) as raised:
        sms.send_code(PHONE, CODE)

    assert raised.value.uncertain


def test_a_broken_connection_raises_without_its_text(smsir):
    smsir.error = TimeoutError(f"timed out sending {CODE} to {PHONE}")

    with pytest.raises(sms.SmsNotSent) as raised:
        sms.send_code(PHONE, CODE)

    assert raised.value.status is None and raised.value.__suppress_context__
    assert CODE not in str(raised.value)


def test_without_a_key_nothing_is_sent(smsir, settings):
    settings.SMS_IR_API_KEY = ""

    with pytest.raises(sms.SmsNotSent):
        sms.send_code(PHONE, CODE)

    assert not smsir.calls


def test_the_fake_backend_keeps_what_it_would_have_sent(settings):
    settings.SMS_BACKEND = "fake"

    sms.send_code(PHONE, CODE)

    assert sms.outbox[-1][0] == PHONE and CODE in sms.outbox[-1][1]


def test_a_delivery_code_says_what_it_opens(smsir):
    sms.send_code(PHONE, CODE, kind="delivery_code")

    _, path, body, _ = smsir.calls[0]
    assert path == "/v1/send/bulk"
    assert CODE in body["messageText"] and body["messageText"].startswith("کد نمایش اطلاعات تحویل")
    # Only a signed-in session can ask for it, so an unasked code means someone else is in.
    assert "اگر خودتان این کد را نخواسته‌اید" in body["messageText"]


def test_a_delivery_code_never_goes_out_on_the_sign_in_template(smsir, settings):
    settings.SMS_IR_TEMPLATE_ID = "123456"

    sms.send_code(PHONE, CODE, kind="delivery_code")
    settings.SMS_IR_DELIVERY_TEMPLATE_ID = "654321"
    sms.send_code(PHONE, CODE, kind="delivery_code")

    assert smsir.calls[0][1] == "/v1/send/bulk"
    assert smsir.calls[1][1:3] == (
        "/v1/send/verify",
        {"mobile": PHONE, "templateId": 654321, "parameters": [{"name": "CODE", "value": CODE}]},
    )


def test_without_its_own_template_or_a_line_a_delivery_code_is_not_sent(smsir, settings):
    settings.SMS_IR_TEMPLATE_ID = "123456"
    settings.SMS_IR_LINE_NUMBER = ""

    with pytest.raises(sms.SmsNotSent):
        sms.send_code(PHONE, CODE, kind="delivery_code")
    assert not smsir.calls
