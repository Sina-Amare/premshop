"""The Telegram Bot API over plain HTTPS, for every app that talks to the shop's bot.

The bot token is part of every request's path, and a network error's text, a
traceback and an error tracker's breadcrumbs all carry it. So every failure is
re-raised as TelegramError from None, keeping only the HTTP status and Telegram's
retry_after; `observability.redact_url` scrubs any token that gets out some other way.

Each thread keeps one connection open: through a VPN or the relay abroad, a new
encrypted connection costs most of a second, and the bot's replies should not.
"""

from __future__ import annotations

import json
import select
import socket
import ssl
import threading
import time
from http.client import HTTPSConnection, InvalidURL
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

from django.conf import settings

HOST = "api.telegram.org"
# Longer idle, and the connection may have been dropped on the way without a word.
IDLE_SECONDS = 30
_local = threading.local()


class TelegramError(Exception):
    def __init__(
        self,
        status: int | None,
        retry_after: int | None = None,
        *,
        uncertain: bool = False,
    ) -> None:
        super().__init__(f"Telegram request failed ({status or 'network'})")
        self.status = status
        self.retry_after = retry_after
        self.uncertain = uncertain


def _parse_json_object(body: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(body)
    except Exception:  # noqa: BLE001 - any non-JSON body (e.g. proxy error page)
        return None
    return parsed if isinstance(parsed, dict) else None


def _retry_after(body: bytes) -> int | None:
    parsed = _parse_json_object(body)
    if parsed is None:
        return None
    try:
        return int(parsed["parameters"]["retry_after"])
    except Exception:  # noqa: BLE001 - any body that is not Telegram's refusal
        return None


def _drop() -> None:
    connection, _local.connection = getattr(_local, "connection", None), None
    if connection is not None:
        connection.close()


def _open(timeout: float) -> HTTPSConnection:
    # The system's proxy, as the urllib client honoured it: a VPN in proxy mode, or a
    # relay set up as one.
    proxy = getproxies().get("https")
    if proxy and not proxy_bypass(HOST):
        address = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
        connection = HTTPSConnection(address.hostname or "", address.port or 80, timeout=timeout)
        connection.set_tunnel(HOST, 443)
        return connection
    return HTTPSConnection(HOST, timeout=timeout)


def _connection(timeout: float) -> HTTPSConnection:
    connection = getattr(_local, "connection", None)
    if connection is not None:
        sock = connection.sock
        # An idle socket that turns readable has been closed by the server.
        if time.monotonic() - _local.used > IDLE_SECONDS or (
            sock is not None and select.select([sock], [], [], 0)[0]
        ):
            _drop()
            connection = None
    if connection is None:
        connection = _local.connection = _open(timeout)
    connection.timeout = timeout
    if connection.sock is not None:
        connection.sock.settimeout(timeout)
    return connection


def call(method: str, payload: dict[str, Any], *, timeout: float = 5) -> Any:
    try:
        connection = _connection(timeout)
        if connection.sock is None and callable(getattr(connection, "connect", None)):
            connection.connect()
    except Exception:  # noqa: BLE001 - DNS, connect, proxy tunnel or TLS failure before POST
        _drop()
        raise TelegramError(None, uncertain=False) from None
    try:
        connection.request(
            "POST",
            f"/bot{settings.TELEGRAM_BOT_TOKEN}/{method}",
            body=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
    except ConnectionRefusedError, socket.gaierror, InvalidURL, ssl.SSLCertVerificationError:
        _drop()
        raise TelegramError(None, uncertain=False) from None
    except Exception:  # noqa: BLE001 - partial POST, broken pipe, reset, or write timeout
        _drop()
        raise TelegramError(None, uncertain=True) from None
    try:
        response = connection.getresponse()
    except Exception:  # noqa: BLE001 - socket/HTTP error after POST was written
        _drop()
        raise TelegramError(None, uncertain=True) from None
    try:
        body = response.read()
        _local.used = time.monotonic()
    except Exception:  # noqa: BLE001 - a body that breaks off (IncompleteRead) included
        _drop()
        body = b""
    if response.status != 200:
        parsed = _parse_json_object(body)
        confirmed_telegram_rejection = parsed is not None and parsed.get("ok") is False
        # Proxy/relay 5xx (especially 502/503/504) or non-JSON 5xx can occur after Telegram
        # already accepted the POST; confirmed 4xx/429 rejections did not post a message.
        uncertain = 500 <= response.status < 600 and not confirmed_telegram_rejection
        if response.status in (502, 503, 504):
            uncertain = True
        raise TelegramError(response.status, _retry_after(body), uncertain=uncertain) from None
    parsed = _parse_json_object(body)
    if parsed is None or parsed.get("ok") is False or "result" not in parsed:
        raise TelegramError(None, uncertain=True) from None
    return parsed["result"]


def _text(text: str, rich: bool) -> dict[str, Any]:
    if rich:
        # A rich message (Bot API 10.1) has headings, tables and paragraphs. Right to left,
        # a line or a cell that opens with a Latin name keeps its Persian in order.
        return {"rich_message": {"html": text, "is_rtl": True}}
    return {"text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}


def send_message(
    chat_id: int,
    text: str,
    *,
    buttons: list[list[dict[str, str]]] | None = None,
    rich: bool = False,
    disable_notification: bool = False,
) -> Any:
    """`text` is Telegram HTML, or with `rich` a rich message's HTML: the caller escapes
    every value it puts in."""
    payload = {"chat_id": chat_id, **_text(text, rich)}
    if disable_notification:
        payload["disable_notification"] = True
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    return call("sendRichMessage" if rich else "sendMessage", payload)


def edit_message(
    chat_id: int,
    message_id: int,
    text: str,
    *,
    buttons: list[list[dict[str, Any]]] | None = None,
    rich: bool = False,
) -> Any:
    """Either kind of message may be edited into the other."""
    payload = {"chat_id": chat_id, "message_id": message_id, **_text(text, rich)}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    return call("editMessageText", payload)


def edit_buttons(chat_id: int, message_id: int, buttons: list[list[dict[str, Any]]]) -> Any:
    markup = {"inline_keyboard": buttons}
    return call(
        "editMessageReplyMarkup",
        {"chat_id": chat_id, "message_id": message_id, "reply_markup": markup},
    )


def delete_message(chat_id: int, message_id: int) -> Any:
    return call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


def answer_callback(callback_id: str, *, text: str = "") -> Any:
    """Stops the pressed button's spinner; `text` shows as a passing note."""
    payload = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text
    return call("answerCallbackQuery", payload)


def get_updates(offset: int | None, timeout: int) -> list[dict[str, Any]]:
    """Long polling: Telegram holds the request open up to `timeout` seconds."""
    payload: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
    if offset is not None:
        payload["offset"] = offset
    return list(call("getUpdates", payload, timeout=timeout + 10))
