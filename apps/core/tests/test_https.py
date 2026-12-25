"""An answer that never ends holds no worker: each case talks to a real local server."""

import socket
import threading
import time
from http.client import HTTPConnection

import pytest

from apps.core import https, telegram

HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n%s\r\n"
SENT = b'{"ok": true, "result": 1}'


@pytest.fixture
def server(monkeypatch):
    """Sends `start`, then a byte every tenth of a second for as long as anyone reads."""
    listening = socket.create_server(("127.0.0.1", 0))
    answers = []

    def serve():
        while True:
            try:
                line, _ = listening.accept()
            except OSError:
                return
            with line:
                line.recv(65536)
                try:
                    line.sendall(answers.pop(0))
                    while True:
                        time.sleep(0.1)
                        line.sendall(b" ")
                except OSError:
                    continue

    def connection(host, port=None, timeout=None):
        return HTTPConnection(*listening.getsockname(), timeout=timeout)

    monkeypatch.setattr(https, "HTTPSConnection", connection)
    monkeypatch.setattr(https, "getproxies", lambda: {})
    monkeypatch.setattr(telegram, "_local", threading.local())
    threading.Thread(target=serve, daemon=True).start()
    yield answers
    listening.close()


@pytest.mark.parametrize(
    "start",
    [
        b"HTTP/1.1 200 OK\r\nX-Slow: ",
        HEAD % (9999, b""),
        # http.client hands the socket over to this answer and forgets it.
        HEAD % (9999, b"Connection: close\r\n"),
    ],
    ids=["headers", "body", "closing"],
)
def test_an_answer_that_drips_in_is_cut_off_on_time(server, start):
    server += [start, start, HEAD % (len(SENT), b"") + SENT]
    began = time.monotonic()
    with pytest.raises(telegram.TelegramError) as caught:
        telegram.call("sendMessage", {}, timeout=0.5)
    assert caught.value.uncertain, "Telegram may have taken the message"
    try:
        # What is left of a body is for its reader to judge.
        https.fetch(
            https.open_connection("shop.test", 0.5), "GET", "/", headers={}, seconds=1, limit=9999
        )
    except OSError:
        pass
    assert 2 <= time.monotonic() - began < 4
    assert telegram.call("getMe", {}) == 1, "the next call has a line of its own"


def test_a_proxy_that_drips_in_its_answer_is_cut_off_on_time(server, monkeypatch):
    monkeypatch.setattr(https, "getproxies", lambda: {"https": "http://relay.test:8080"})
    server.append(b"HTTP/1.1 200 OK\r\nX-Slow: ")
    began = time.monotonic()
    with pytest.raises(OSError):
        https.fetch(
            https.open_connection("shop.test", 0.5), "GET", "/", headers={}, seconds=1, limit=9999
        )
    assert time.monotonic() - began < 3


def test_a_telegram_answer_without_an_end_is_not_kept(server, monkeypatch):
    monkeypatch.setattr(telegram, "MAX_ANSWER_BYTES", 1000)
    server += [HEAD % (5000, b"") + SENT.ljust(5000), HEAD % (len(SENT), b"") + SENT]
    with pytest.raises(telegram.TelegramError):
        telegram.call("getMe", {})
    assert telegram.call("getMe", {}) == 1
