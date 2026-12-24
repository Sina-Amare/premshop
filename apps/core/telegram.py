"""The Telegram Bot API over plain HTTPS, for every app that talks to the shop's bot.

The bot token is part of every request's path, and a network error's text, a
traceback and an error tracker's breadcrumbs all carry it. So every failure is
re-raised as TelegramError from None, keeping only the HTTP status and Telegram's
retry_after; `observability.redact_url` scrubs any token that gets out some other way.

Each thread keeps one connection open: through a VPN or the relay abroad, a new
encrypted connection costs most of a second, and the bot's replies should not.
"""

from __future__ import annotations

import hashlib
import json
import select
import socket
import ssl
import threading
import time
import uuid
from base64 import b64encode
from functools import lru_cache
from http.client import HTTPSConnection, InvalidURL
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies, proxy_bypass

from django.conf import settings
from django.core.cache import cache

HOST = "api.telegram.org"
# Longer idle, and the connection may have been dropped on the way without a word.
IDLE_SECONDS = 30
CONFETTI_EFFECT_ID = "5046509860389126442"
HERO_MEDIA_ID = "hero"
HERO_VIDEO_TAG = f'<video src="tg://video?id={HERO_MEDIA_ID}"></video>'
_HERO_CACHE_PREFIX = "telegram:hero-file-id:"
_local = threading.local()


class TelegramError(Exception):
    def __init__(
        self,
        status: int | None,
        retry_after: int | None = None,
        *,
        uncertain: bool = False,
        not_modified: bool = False,
    ) -> None:
        super().__init__(f"Telegram request failed ({status or 'network'})")
        self.status = status
        self.retry_after = retry_after
        self.uncertain = uncertain
        self.not_modified = not_modified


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
        headers = {}
        if address.username:
            login = f"{unquote(address.username)}:{unquote(address.password or '')}"
            headers["Proxy-Authorization"] = f"Basic {b64encode(login.encode()).decode()}"
        connection.set_tunnel(HOST, 443, headers=headers)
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


def _encode_multipart(
    fields: dict[str, Any], files: dict[str, tuple[str, bytes, str]]
) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        rendered = value if isinstance(value, str) else json.dumps(value)
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{rendered}\r\n'.encode()
        )
    for name, (filename, data, content_type) in files.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n".encode() + data + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def call(
    method: str,
    payload: dict[str, Any],
    *,
    timeout: float = 5,
    files: dict[str, tuple[str, bytes, str]] | None = None,
) -> Any:
    try:
        connection = _connection(timeout)
        if connection.sock is None and callable(getattr(connection, "connect", None)):
            connection.connect()
    except Exception:  # noqa: BLE001 - DNS, connect, proxy tunnel or TLS failure before POST
        _drop()
        raise TelegramError(None, uncertain=False) from None
    try:
        if files:
            request_body, content_type = _encode_multipart(payload, files)
        else:
            request_body, content_type = json.dumps(payload).encode(), "application/json"
        connection.request(
            "POST",
            f"/bot{settings.TELEGRAM_BOT_TOKEN}/{method}",
            body=request_body,
            headers={"Content-Type": content_type},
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
        description = (
            parsed.get("description", "")
            if parsed is not None and isinstance(parsed.get("description"), str)
            else ""
        )
        not_modified = response.status == 400 and "message is not modified" in description.lower()
        # Proxy/relay 5xx (especially 502/503/504) or non-JSON 5xx can occur after Telegram
        # already accepted the POST; confirmed 4xx/429 rejections did not post a message.
        uncertain = 500 <= response.status < 600 and not confirmed_telegram_rejection
        if response.status in (502, 503, 504):
            uncertain = True
        raise TelegramError(
            response.status,
            _retry_after(body),
            uncertain=uncertain,
            not_modified=not_modified,
        ) from None
    parsed = _parse_json_object(body)
    if parsed is None or parsed.get("ok") is False or "result" not in parsed:
        raise TelegramError(None, uncertain=True) from None
    return parsed["result"]


def _text(text: str, rich: bool, media: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if rich:
        # A rich message (Bot API 10.1+) has headings, tables, drawers and media blocks.
        # Right to left, a line or cell opening with a Latin name keeps its Persian in order.
        rich_payload: dict[str, Any] = {"html": text, "is_rtl": True}
        if media:
            rich_payload["media"] = media
        return {"rich_message": rich_payload}
    return {"text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}


def send_message(
    chat_id: int,
    text: str,
    *,
    buttons: list[list[dict[str, Any]]] | None = None,
    rich: bool = False,
    disable_notification: bool = False,
    media: list[dict[str, Any]] | None = None,
    files: dict[str, tuple[str, bytes, str]] | None = None,
    effect_id: str | None = None,
) -> Any:
    """`text` is Telegram HTML, or with `rich` a rich message's HTML: the caller escapes
    every value it puts in."""
    payload = {"chat_id": chat_id, **_text(text, rich, media=media)}
    if disable_notification:
        payload["disable_notification"] = True
    if effect_id:
        payload["message_effect_id"] = effect_id
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    method = "sendRichMessage" if rich else "sendMessage"
    if files:
        return call(method, payload, timeout=20, files=files)
    return call(method, payload)


def edit_message(
    chat_id: int,
    message_id: int,
    text: str,
    *,
    buttons: list[list[dict[str, Any]]] | None = None,
    rich: bool = False,
    media: list[dict[str, Any]] | None = None,
    files: dict[str, tuple[str, bytes, str]] | None = None,
) -> Any:
    """Either kind of message may be edited into the other."""
    payload = {"chat_id": chat_id, "message_id": message_id, **_text(text, rich, media=media)}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    if files:
        return call("editMessageText", payload, timeout=20, files=files)
    return call("editMessageText", payload)


@lru_cache(maxsize=2)
def _read_hero_asset(path: Path) -> tuple[str, bytes] | None:
    if not path.is_file():
        return None
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()[:12]
    return digest, data


def extract_media_file_id(result: Any) -> str | None:
    """Read the Telegram file_id of the first animation/video block in a rich message."""
    if not isinstance(result, dict):
        return None
    rich_message = result.get("rich_message")
    if not isinstance(rich_message, dict):
        return None
    for block in rich_message.get("blocks") or ():
        if not isinstance(block, dict):
            continue
        for key in ("animation", "video", "photo"):
            media = block.get(key)
            if isinstance(media, dict) and isinstance(media.get("file_id"), str):
                return media["file_id"]
    return None


def hero_payload(
    text: str,
) -> tuple[str, list[dict[str, Any]] | None, dict[str, tuple[str, bytes, str]] | None, str | None]:
    """Wrap `text` with the bot's looping hero banner when available.

    Reuses the cached Telegram `file_id` over plain JSON once uploaded, and falls back to
    a multipart upload on cache miss. Returns `(html, media, files, cache_key)`.
    """
    asset = _read_hero_asset(Path(settings.BASE_DIR) / "static" / "telegram" / "bot-hero.mp4")
    if asset is None:
        return text, None, None, None
    digest, data = asset
    cache_key = f"{_HERO_CACHE_PREFIX}{digest}"
    file_id = cache.get(cache_key)
    html = f"{HERO_VIDEO_TAG}\n{text}"
    if isinstance(file_id, str) and file_id:
        media = [{"id": HERO_MEDIA_ID, "media": {"type": "animation", "media": file_id}}]
        return html, media, None, cache_key
    media = [
        {"id": HERO_MEDIA_ID, "media": {"type": "animation", "media": f"attach://{HERO_MEDIA_ID}"}}
    ]
    files = {HERO_MEDIA_ID: ("bot-hero.mp4", data, "video/mp4")}
    return html, media, files, cache_key


def remember_hero_file_id(cache_key: str | None, result: Any) -> None:
    if not cache_key:
        return
    file_id = extract_media_file_id(result)
    if file_id:
        cache.set(cache_key, file_id, timeout=30 * 24 * 3600)


def clear_hero_file_id(cache_key: str | None) -> None:
    if cache_key:
        cache.delete(cache_key)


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
