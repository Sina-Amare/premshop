"""A word to the operator outside the panel: the private Telegram channel and the alert mailbox."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from html import escape
from typing import Any

from django.conf import settings

from apps.core import telegram
from apps.core.email import send_templated_email

logger = logging.getLogger(__name__)
# Unicode bidi isolates: LRI for strictly left-to-right tokens (amounts, IPs, handles),
# FSI for mixed names whose reading direction should follow their first strong character.
LRI, FSI, PDI = "\u2066", "\u2068", "\u2069"


def isolate_ltr(text: str) -> str:
    """Wrap a strictly left-to-right token (currency amount, IP, handle) inside a Persian line."""
    return f"{LRI}{text}{PDI}" if text else ""


def isolate_name(text: str) -> str:
    """Wrap a product or supplier name with first-strong isolation so Persian names stay RTL."""
    return f"{FSI}{text}{PDI}" if text else ""


def code_html(value: str) -> str:
    """Render an escaped monospace token isolated left-to-right without hidden chars inside <code>."""
    return f"{LRI}<code>{escape(value)}</code>{PDI}"


def panel_button(
    label: str, url: str, *, style: str = "primary"
) -> list[list[dict[str, Any]]] | None:
    """Telegram rejects non-HTTPS URLs (such as local 127.0.0.1) in inline keyboard buttons."""
    if not url or not url.startswith("https://"):
        return None
    return [[{"text": label, "url": url, "style": style}]]


def event_card(
    icon: str,
    title: str,
    rows: Sequence[tuple[str, str]],
    *,
    footer: str = "",
    link: tuple[str, str] | None = None,
    raw_values: bool = False,
) -> str:
    """Build a compact Telegram HTML card for the private operator events channel.

    Pass `raw_values=True` only when every row value is already HTML-escaped by the caller.
    """
    heading = f"<b>{escape(icon)} {escape(title)}</b>" if icon else f"<b>{escape(title)}</b>"
    parts = [heading]
    lines: list[str] = []
    for label, value in rows:
        if not value:
            continue
        rendered = value if raw_values else escape(value)
        lines.append(f"{escape(label)}: {rendered}" if label else rendered)
    if lines:
        parts.append("<blockquote>" + "\n".join(lines) + "</blockquote>")
    if footer:
        parts.append(escape(footer))
    if link:
        link_label, link_url = link
        if link_url:
            parts.append(f'<a href="{escape(link_url, quote=True)}">{escape(link_label)}</a>')
    return "\n".join(parts)


def operator_telegram_configured() -> bool:
    return bool(settings.TELEGRAM_BOT_TOKEN and settings.OPERATOR_TELEGRAM_CHAT_ID is not None)


def send_operator_event(
    about: str,
    message: str,
    *,
    silent: bool = False,
    buttons: list[list[dict[str, Any]]] | None = None,
) -> bool:
    """Send a Telegram-only operational card to the private operator channel."""
    chat = settings.OPERATOR_TELEGRAM_CHAT_ID if settings.TELEGRAM_BOT_TOKEN else None
    if chat is None:
        return True
    try:
        telegram.send_message(
            int(chat),
            message,
            buttons=buttons,
            disable_notification=silent,
        )
    except Exception as error:  # noqa: BLE001 - caller decides whether to retry
        logger.error("%s: Telegram failed: %s", about, type(error).__name__)
        # One that may have arrived is not sent again.
        return getattr(error, "uncertain", False)
    return True


def tell_operator(
    about: str,
    message: str,
    template: str,
    context: dict[str, Any],
    *,
    silent: bool = False,
    buttons: list[list[dict[str, Any]]] | None = None,
) -> bool:
    """`message` is Telegram HTML, `template` the email. Each channel goes whether or not the
    other does. False when every channel that is set failed, so the caller may try again."""
    chat = settings.OPERATOR_TELEGRAM_CHAT_ID if settings.TELEGRAM_BOT_TOKEN else None
    mailbox = settings.OPERATOR_ALERT_EMAIL.strip()
    if chat is None and not mailbox:
        logger.warning(
            "%s not sent: OPERATOR_TELEGRAM_CHAT_ID and OPERATOR_ALERT_EMAIL are blank", about
        )
        return True

    told = False
    if chat is not None:
        try:
            telegram.send_message(
                int(chat),
                message,
                buttons=buttons,
                disable_notification=silent,
            )
            told = True
        except Exception as error:  # noqa: BLE001 - the email still goes when Telegram fails
            logger.error("%s: Telegram failed: %s", about, type(error).__name__)
    if mailbox:
        try:
            send_templated_email(template, to=[mailbox], context=context)
            told = True
        except Exception as error:  # noqa: BLE001 - what failed is in the log
            logger.error("%s: email failed: %s", about, type(error).__name__)
    return told
