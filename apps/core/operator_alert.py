"""A word to the operator outside the panel: the private Telegram channel and the alert mailbox."""

from __future__ import annotations

import logging
from typing import Any

from django.conf import settings

from apps.core import telegram
from apps.core.email import send_templated_email

logger = logging.getLogger(__name__)


def tell_operator(about: str, message: str, template: str, context: dict[str, Any]) -> bool:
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
            telegram.send_message(int(chat), message)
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
