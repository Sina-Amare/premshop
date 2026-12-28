"""Linking a customer's Telegram, and everything the shop's bot hears.

A link is completed only by a token the site issued to a signed-in account. The bot
never hands out a web link that links on click: a scammer could send a victim one,
and the victim's account would be tied to the scammer's Telegram, which receives
sign-in codes once S8c lands.
"""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from functools import partial
from html import escape
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import InterfaceError, OperationalError, connection, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.accounts.models import User
from apps.core import ratelimit, support, telegram
from apps.core import telegram_emoji as emoji
from apps.core.email import send_templated_email
from apps.core.formatting import mask_phone

logger = logging.getLogger(__name__)

LINK_SECONDS = 10 * 60
OFFSET_KEY = "telegram:update-offset"
DOWN_KEY = "telegram:poll-down"
COMMANDS_KEY = "telegram:commands:v2"

# Every screen is a rich message that opens with its emoji and title as a heading, and its
# links are buttons.
CONFIRM = (
    f"<h2>{emoji.LINK} اتصال تلگرام به PremShop</h2>"
    "{account}"
    "<aside><p>اگر این حساب کاربری برای خودتان است، اتصال را تأیید کنید.</p></aside>"
)
ACCOUNT_LINE = (
    f"<table bordered compact><tr><th>{emoji.ACCOUNT} حساب کاربری</th>"
    "<td><code>{label}</code></td></tr></table>"
)
CONFIRM_BUTTON = f"{emoji.CONFIRM} تأیید اتصال"
LINKED = (
    f"<h2>{emoji.CONFIRM} تلگرام به حساب کاربری PremShop شما وصل شد</h2>"
    "<aside><p>از این پس خبرهای سفارش، از تأیید پرداخت تا تحویل، به این حساب تلگرام هم می‌رسد.</p></aside>"
)
SLOW = "چند لحظه صبر کنید و دوباره امتحان کنید."
COMMAND = "پنل سفارش‌ها"
ORDERS_COMMAND = "سفارش‌های در جریان"
SUPPORT_COMMAND = "پشتیبانی و راهنما"

Buttons = list[list[dict[str, Any]]]
Screen = tuple[str, Buttons]
# The orders app draws the panel's screens, since accounts may not import orders: it
# registers `render(user, screen)` here as it starts (orders.apps).
_panel: Callable[[User, str], Screen] | None = None


def register_panel(render: Callable[[User, str], Screen]) -> None:
    global _panel
    _panel = render


def _screen(user: User, name: str) -> Screen:
    if _panel is None:
        raise RuntimeError("The bot's panel is not registered")
    return _panel(user, name)


LIMITED = (
    f"<h2>{emoji.LIMITED} محدودیت اتصال تلگرام</h2>"
    "<aside><p>با این حساب تلگرام در هر ۲۴ ساعت بیشتر از ۵ بار نمی‌توانید اتصال را تأیید کنید.</p></aside>"
)
EXPIRED = (
    f"<h2>{emoji.EXPIRED} اعتبار لینک تمام شد</h2>"
    "<aside><p>از صفحه‌ی حساب کاربری لینک جدیدی بگیرید.</p></aside>"
)
# The steps are paragraphs: a rich message numbers a list in Latin digits.
POINTER = (
    f"<h2>{emoji.BOT} ربات سفارش‌های PremShop</h2>"
    "<p>با اتصال حساب تلگرامتان، <mark>تأیید پرداخت، زمان تحویل و وضعیت هر سفارش</mark> را همین‌جا پیگیری کنید.</p>"
    f"<details open><summary>{emoji.GUIDE} راهنمای اتصال در ۳ مرحله</summary>"
    "<p>۱. در سایت وارد حساب کاربری شوید.</p>"
    "<p>۲. در صفحه‌ی حساب کاربری، «اتصال تلگرام» و بعد «باز کردن تلگرام» را بزنید.</p>"
    "<p>۳. در ربات «شروع» و بعد «تأیید اتصال» را بزنید.</p>"
    "</details>"
    "<hr/>"
    '<footer>پیام‌هایی که اینجا می‌نویسید به دست ما نمی‌رسد. به <a href="{support_url}">پشتیبانی</a> پیام بدهید.</footer>'
)
SUPPORT_SCREEN = (
    f"<h2>{emoji.SUPPORT} پشتیبانی و راهنمای PremShop</h2>"
    "<table bordered striped compact>"
    f"<tr><th>{emoji.SUPPORT} گفت‌وگو با پشتیبانی</th><td>{{support_handle}}</td></tr>"
    f"<tr><th>{emoji.CLOCK} ساعت پاسخ‌گویی</th><td>{{hours}}</td></tr>"
    "</table>"
    "<aside><p>پیام‌هایی که در این ربات می‌نویسید به دست ما نمی‌رسد. برای پیگیری سفارش یا سؤال پیش از خرید، به پشتیبانی پیام بدهید.</p></aside>"
    f"<details><summary>{emoji.SHIELD} نکته‌ی امنیتی</summary>"
    "<p>پشتیبانی هیچ‌وقت رمز کارت، رمز پویا یا کد ورود به سایت را از شما نمی‌خواهد.</p>"
    "</details>"
)


def _link_settings(text: str) -> dict[str, Any]:
    return {"text": text, "url": f"{_account_url()}#telegram"}


def _pointer() -> Screen:
    """The reply to anyone the bot does not know: what it is for and how to link."""
    support_url = escape(support.details()["telegram_url"])
    return POINTER.format(support_url=support_url), [
        [{**_link_settings(f"{emoji.LINK} اتصال حساب"), "style": "primary"}],
        [
            {"text": f"{emoji.BUY} خرید از سایت", "url": settings.SITE_URL + reverse("home")},
            {"text": f"{emoji.SUPPORT} پشتیبانی", "url": support.details()["telegram_url"]},
        ],
    ]


def _support_screen(*, linked: bool) -> Screen:
    contact = support.details()
    text = SUPPORT_SCREEN.format(
        support_handle=f"\u2066{escape(contact['telegram'])}\u2069", hours=contact["hours"]
    )
    buttons: Buttons = [
        [
            {
                "text": f"{emoji.SUPPORT} پیام به پشتیبانی",
                "url": contact["telegram_url"],
                "style": "primary",
            }
        ],
    ]
    if linked:
        buttons.append([{"text": f"{emoji.BACK} بازگشت", "callback_data": "p:home"}])
    else:
        buttons.append([_link_settings(f"{emoji.LINK} اتصال حساب")])
    return text, buttons


def _expired() -> Screen:
    return EXPIRED, [[{**_link_settings(f"{emoji.LINK} دریافت لینک جدید"), "style": "primary"}]]


def _digest(token: str) -> str:
    # Stored as an HMAC, as sign-in codes are: a cache dump must not yield a live link.
    return salted_hmac("apps.accounts.telegram.link", token).hexdigest()


def _record_key(token: str) -> str:
    return f"telegram-link:{_digest(token)}"


def _current_key(user_id: int) -> str:
    return f"telegram-link-user:{user_id}"


def _confirmed_key(token: str) -> str:
    return f"telegram-link-done:{_digest(token)}"


def _failed_key(token: str) -> str:
    return f"telegram-link-failed:{_digest(token)}"


def _confirmed_for(token: str, telegram_id: int) -> bool:
    try:
        done = cache.get(_confirmed_key(token))
    except Exception:  # noqa: BLE001 - fall back to expired when cache is unreachable
        return False
    return bool(
        done
        and done[1] == telegram_id
        and User.objects.filter(pk=done[0], telegram_id=telegram_id, is_active=True).exists()
    )


def _account_url() -> str:
    return settings.SITE_URL + reverse("account")


def start_link(user: User) -> str:
    """Issue the account's one live link token; issuing another replaces it."""
    token = secrets.token_urlsafe(16)
    cancel_link(user)
    cache.set(_record_key(token), user.pk, timeout=LINK_SECONDS)
    cache.set(_current_key(user.pk), _digest(token), timeout=LINK_SECONDS)
    return token


def cancel_link(user: User) -> None:
    """The account's link that is still open, if any, connects nothing from now on."""
    previous = cache.get(_current_key(user.pk))
    if previous:
        cache.delete_many([f"telegram-link:{previous}", _current_key(user.pk)])


def deep_link(token: str) -> str:
    return f"https://t.me/{settings.TELEGRAM_BOT_USERNAME}?start={token}"


def bot_url() -> str:
    """The bot's chat; nothing while a blank token switches Telegram off, never a bare t.me."""
    return f"https://t.me/{settings.TELEGRAM_BOT_USERNAME}" if settings.TELEGRAM_BOT_TOKEN else ""


def link_owner(token: str) -> User | None:
    """The account a live token would link, without spending the token."""
    user_id = cache.get(_record_key(token))
    if user_id is None or cache.get(_current_key(user_id)) != _digest(token):
        return None
    return User.objects.filter(pk=user_id, is_active=True).first()


def link_is_waiting(user: User, token: str) -> bool:
    """The account page keeps polling while the claimed link is being saved."""
    return cache.get(_current_key(user.pk)) == _digest(token) and not cache.get(_failed_key(token))


def account_label(user: User) -> str:
    """How the bot names an account: its number half hidden, isolated left to right so
    the bullets cannot flip its halves; an account with no number, by its email; one with
    neither (its number moved to another account), by nothing."""
    if user.phone:
        return f"\u2066{mask_phone(user.phone)}\u2069"
    if not user.email:
        return ""
    local, _, domain = user.email.partition("@")
    return f"{local[:1]}•••@{domain}"


def _account_line(user: User) -> str:
    label = account_label(user)
    return ACCOUNT_LINE.format(label=escape(label)) if label else ""


def confirm_link(token: str, sender: dict[str, Any]) -> User | None:
    """Spend a live token on the sender's Telegram. None if it is spent or never was."""
    user = link_owner(token)
    # The delete that succeeds is the single use, as in otp.verify.
    if user is None or not cache.delete(_record_key(token)):
        return None
    try:
        telegram_id = int(sender["id"])
        username = str(sender.get("username") or "")
        # Never the display name: it is free text, and a scammer can name theirs as the shop.
        handle = f"@{username}" if username else str(telegram_id)
        with transaction.atomic():
            changed = True
            for holder in (
                User.objects.select_for_update(no_key=True)
                .filter(Q(pk=user.pk) | Q(telegram_id=telegram_id))
                .order_by("pk")
            ):
                if holder.pk == user.pk:
                    changed = holder.telegram_id != telegram_id
                    continue
                # One Telegram, one account: it moves, and its old account is told.
                User.objects.filter(pk=holder.pk).update(
                    telegram_id=None, telegram_username="", telegram_linked_at=None
                )
                transaction.on_commit(partial(_notify, holder, "moved", handle))
            User.objects.filter(pk=user.pk).update(
                telegram_id=telegram_id,
                telegram_username=username,
                telegram_linked_at=timezone.now(),
            )
            # A relink that changes nothing sends nothing: each email draws on the mail budget.
            if changed:
                transaction.on_commit(partial(_notify, user, "linked", handle))
    except Exception:
        # A newer link can replace the account's pointer while this one is being saved.
        # End only this token's wait, without touching the pointer.
        try:
            cache.set(_failed_key(token), True, timeout=LINK_SECONDS)
        except Exception as error:  # noqa: BLE001
            logger.warning("telegram link failure marker not cached: %s", type(error).__name__)
        raise
    # Remember which link this token completed so a double-tap says «already linked»,
    # while an expired token for another account still says the link expired. Best-effort:
    # a cache hiccup must never hide a link that already committed.
    try:
        cache.set(_confirmed_key(token), (user.pk, telegram_id), timeout=LINK_SECONDS)
    except Exception as error:  # noqa: BLE001
        logger.warning("telegram link confirm marker not cached: %s", type(error).__name__)
    return user


def unlink(user: User) -> None:
    cancel_link(user)
    with transaction.atomic():
        holder = User.objects.select_for_update(no_key=True).get(pk=user.pk)
        if holder.telegram_id is None:
            return
        handle = f"@{holder.telegram_username}" if holder.telegram_username else ""
        User.objects.filter(pk=user.pk).update(
            telegram_id=None, telegram_username="", telegram_linked_at=None
        )
        transaction.on_commit(partial(_notify, holder, "unlinked", handle))


def _notify(user: User, state: str, handle: str) -> None:
    # The chat itself confirms the change; the mail is a second word to the address,
    # when the account has one.
    if not user.email:
        return
    # Imported here because the tasks module imports this one.
    from apps.accounts import tasks

    try:
        # The worker mails it: the bot answers everybody in one loop, and a slow mail server
        # would hold them all.
        tasks.send_link_notice(user.pk, user.email, state, handle, timezone.now())
    except Exception as error:  # noqa: BLE001 - a notice cannot undo the link
        logger.error(
            "telegram link notice not queued for user %s: %s", user.pk, type(error).__name__
        )


def mail_notice(user_id: int, email: str, state: str, handle: str, changed_at: datetime) -> None:
    try:
        send_templated_email(
            "telegram_changed",
            to=[email],
            context={
                "state": state,
                "telegram": handle,
                "changed_at": changed_at,
                "account_url": _account_url(),
            },
        )
    except Exception as error:  # noqa: BLE001 - nothing retries it, so the log says so
        status = getattr(error, "smtp_code", None)
        logger.error(
            "telegram link notice not sent for user %s: %s%s",
            user_id,
            type(error).__name__,
            f" (SMTP {status})" if isinstance(status, int) else "",
        )


def _private_chat(message: dict[str, Any]) -> int | None:
    """The chat's id when it is a private chat; groups and channels link nothing."""
    chat = message.get("chat") or {}
    return int(chat["id"]) if chat.get("type") == "private" else None


def handle_update(update: dict[str, Any]) -> None:
    if "callback_query" in update:
        _pressed(update["callback_query"])
    elif "message" in update:
        _messaged(update["message"])


def _messaged(message: dict[str, Any]) -> None:
    chat_id = _private_chat(message)
    if chat_id is None:
        return
    command, _, token = str(message.get("text") or "").partition(" ")
    token = token.strip()
    user = link_owner(token) if command == "/start" and token else None
    linked = None if token else User.objects.filter(telegram_id=chat_id, is_active=True).first()
    # Messages spend the presses' budget: each costs queries and Telegram calls, and a
    # scripted /start loop would keep the one poll loop from other customers.
    if not ratelimit.hit(ratelimit.TELEGRAM_PANEL_PRESSES, str(chat_id)):
        return
    if user is not None:
        # The bot's one green button: the customer's own yes.
        button = {"text": CONFIRM_BUTTON, "callback_data": f"link:{token}", "style": "success"}
        _send_screen(chat_id, (CONFIRM.format(account=_account_line(user)), [[button]]))
    elif command == "/start" and token:
        _send_screen(chat_id, _expired())
    elif command == "/support":
        _send_screen(chat_id, _support_screen(linked=linked is not None))
    elif linked is not None:
        _open_panel(chat_id, linked, screen="l:current" if command == "/orders" else "home")
    else:
        _send_screen(chat_id, _pointer(), hero=True)
    if command.startswith("/"):
        # The customer's own command goes too: the chat keeps one screen and the notices.
        with suppress(telegram.TelegramError):
            telegram.delete_message(chat_id, int(message["message_id"]))


def _send_rich(
    chat_id: int,
    text: str,
    buttons: Buttons,
    *,
    hero: bool = False,
    effect_id: str | None = None,
) -> Any:
    if not hero:
        return telegram.send_message(chat_id, text, buttons=buttons, rich=True, effect_id=effect_id)
    html, media, files, cache_key = telegram.hero_payload(text)
    try:
        sent = telegram.send_message(
            chat_id,
            html,
            buttons=buttons,
            rich=True,
            media=media,
            files=files,
            effect_id=effect_id,
        )
    except telegram.TelegramError as error:
        if error.status != 400 or not media:
            raise
        telegram.clear_hero_file_id(cache_key)
        return telegram.send_message(chat_id, text, buttons=buttons, rich=True, effect_id=effect_id)
    telegram.remember_hero_file_id(cache_key, sent)
    return sent


def _edit_rich(
    chat_id: int, message_id: int, text: str, buttons: Buttons, *, hero: bool = False
) -> Any:
    if not hero:
        try:
            return telegram.edit_message(chat_id, message_id, text, buttons=buttons, rich=True)
        except telegram.TelegramError as error:
            if error.not_modified:
                return None
            raise
    html, media, files, cache_key = telegram.hero_payload(text)
    try:
        edited = telegram.edit_message(
            chat_id, message_id, html, buttons=buttons, rich=True, media=media, files=files
        )
    except telegram.TelegramError as error:
        if error.not_modified:
            return None
        if error.status != 400 or not media:
            raise
        telegram.clear_hero_file_id(cache_key)
        return telegram.edit_message(chat_id, message_id, text, buttons=buttons, rich=True)
    telegram.remember_hero_file_id(cache_key, edited)
    return edited


def _send_screen(chat_id: int, screen: Screen, *, hero: bool = False) -> None:
    """Before a chat is linked it keeps one screen (the pointer, an expired link, the
    confirmation): a new one retires the last, as a linked chat's panel does."""
    text, buttons = screen
    sent = _send_rich(chat_id, text, buttons, hero=hero)
    key = f"telegram-screen:{chat_id}"
    previous = cache.get(key)
    # Telegram deletes a bot's message only within 48 hours; past that _retire strips buttons.
    cache.set(key, sent["message_id"], timeout=48 * 3600)
    if previous:
        _retire(chat_id, previous)


def _show(
    callback: dict[str, Any],
    chat_id: int,
    message_id: int,
    screen: Screen,
    *,
    hero: bool = False,
    answer: str = "",
) -> None:
    """Draw the pressed message's next screen, then answer the press.

    The edit replaces the pressed button, so the customer sees the result after one round
    trip to Telegram rather than two; the answer only ends Telegram's wait, and goes even
    when the edit is refused.
    """
    text, buttons = screen
    try:
        _edit_rich(chat_id, message_id, text, buttons, hero=hero)
    finally:
        _answer(callback["id"], answer)


def _pressed(callback: dict[str, Any]) -> None:
    message = callback.get("message") or {}
    chat_id = _private_chat(message)
    if chat_id is None:
        return
    sender = callback["from"]
    # Each press costs calls in the one loop that serves everybody, whoever presses whatever:
    # past the limit the first is told to wait, and the rest cost nothing.
    limit = ratelimit.TELEGRAM_PANEL_PRESSES
    presses = ratelimit.count(limit, str(sender["id"]))
    if presses > limit.times:
        if presses == limit.times + 1:
            _answer(callback["id"], SLOW)
        return
    data = str(callback.get("data") or "")
    if data.startswith("p:"):
        _pressed_panel(callback, chat_id, int(message["message_id"]), data.removeprefix("p:"))
        return
    token = data.removeprefix("link:")
    user: User | None = None
    screen: Screen
    if link_owner(token) is not None and not ratelimit.hit(
        ratelimit.TELEGRAM_CONFIRMS_PER_TELEGRAM, str(sender["id"])
    ):
        screen = (LIMITED, [])
    elif (user := confirm_link(token, sender)) is not None:
        screen = (LINKED, [[_link_settings(f"{emoji.LINK} مدیریت اتصال")]])
    elif _confirmed_for(token, int(sender["id"])):
        _answer(callback["id"], "تلگرام وصل است.")
        return
    else:
        screen = _expired()
    message_id = int(message["message_id"])
    try:
        _show(callback, chat_id, message_id, screen, answer="تلگرام وصل شد." if user else "")
    finally:
        # A refused edit does not undo the link. Retire the note only when the panel is sent.
        if user is not None:
            _open_panel(chat_id, user, celebrate=True)
            _retire(chat_id, message_id)


def _answer(callback_id: str, text: str = "") -> None:
    # A press queued through an outage is answered past Telegram's window, which refuses
    # it; the press itself must still be carried out.
    with suppress(telegram.TelegramError):
        telegram.answer_callback(callback_id, text=text)


def _panel_key(chat_id: int) -> str:
    return f"telegram-panel:{chat_id}"


def _open_panel(chat_id: int, user: User, *, screen: str = "home", celebrate: bool = False) -> None:
    text, buttons = _screen(user, screen)
    effect_id = telegram.CONFETTI_EFFECT_ID if celebrate else None
    sent = _send_rich(chat_id, text, buttons, hero=(screen == "home"), effect_id=effect_id)
    previous = cache.get(_panel_key(chat_id))
    cache.set(_panel_key(chat_id), sent["message_id"], timeout=None)
    if previous:
        _retire(chat_id, previous)


def _retire(chat_id: int, message_id: int) -> None:
    """An old panel goes; past Telegram's 48 hours for deleting, it loses its buttons."""
    try:
        telegram.delete_message(chat_id, message_id)
    except telegram.TelegramError:
        with suppress(telegram.TelegramError):  # already gone: the customer deleted it
            telegram.edit_buttons(chat_id, message_id, [])


def _pressed_panel(callback: dict[str, Any], chat_id: int, message_id: int, screen: str) -> None:
    presser = int(callback["from"]["id"])
    # Every press asks again whose Telegram this is: the button itself proves nothing.
    user = User.objects.filter(telegram_id=presser, is_active=True).first()
    if user is None:
        _show(callback, chat_id, message_id, _pointer(), hero=True)
        return
    if screen == "support":
        _show(callback, chat_id, message_id, _support_screen(linked=True))
        return
    rendered = _screen(user, screen)
    is_home = rendered[0].startswith(f"<h2>{emoji.HOME} ")
    _show(callback, chat_id, message_id, rendered, hero=is_home)


def _list_commands() -> None:
    # Once a day: the menu beside the message box lists the bot's entry commands.
    if not cache.add(COMMANDS_KEY, True, timeout=24 * 60 * 60):
        return
    commands = [
        {"command": "start", "description": COMMAND},
        {"command": "orders", "description": ORDERS_COMMAND},
        {"command": "support", "description": SUPPORT_COMMAND},
    ]
    try:
        telegram.call(
            "setMyCommands", {"commands": commands, "scope": {"type": "all_private_chats"}}
        )
    except telegram.TelegramError:
        cache.delete(COMMANDS_KEY)  # the next poll window tries again


def poll(seconds: float = 55) -> int:
    """Fetch and answer the bot's updates for about `seconds`. Returns how many arrived.

    Each update's offset is kept the moment it is handled, so a crash replays at most
    the update in hand. One outage logs one ERROR, which error tracking turns into one
    event, then WARNINGs until Telegram answers again.
    """
    if not settings.TELEGRAM_BOT_TOKEN:
        return 0
    _list_commands()
    deadline = time.monotonic() + seconds
    received = 0
    while True:
        wait = max(0, min(25, int(deadline - time.monotonic())))
        try:
            updates = telegram.get_updates(cache.get(OFFSET_KEY), wait)
        except telegram.TelegramError as error:
            first = cache.add(DOWN_KEY, True, timeout=None)
            logger.log(
                logging.ERROR if first else logging.WARNING,
                "telegram poll failed: TelegramError %s",
                error.status or "network",
            )
            return received
        if cache.delete(DOWN_KEY):
            logger.info("telegram poll recovered")
        for update in updates:
            try:
                handle_update(update)
            except telegram.TelegramError as error:
                # A refused reply, such as a 429 in a burst: worth a breadcrumb, not an event each.
                logger.warning(
                    "telegram reply for update %s failed: TelegramError %s",
                    update.get("update_id"),
                    error.status or "network",
                )
            except Exception as error:  # noqa: BLE001 - one bad update must not block the rest
                # A lost database is not the update's fault: Telegram keeps it for the next poll,
                # which the worker starts on a new connection.
                lost = isinstance(error, (OperationalError, InterfaceError))
                if lost and not connection.is_usable():
                    raise
                logger.error(
                    "telegram update %s failed: %s", update.get("update_id"), type(error).__name__
                )
            cache.set(OFFSET_KEY, int(update["update_id"]) + 1, timeout=None)
            received += 1
            if time.monotonic() >= deadline:
                break  # Telegram keeps the rest of the batch for the next poll
        if time.monotonic() >= deadline:
            return received
