import logging
import re
import time
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
import time_machine
from django.core import mail
from django.core.cache import cache
from django.db import OperationalError, close_old_connections, connection
from django.urls import reverse
from django.utils import timezone
from huey.contrib.djhuey import HUEY

from apps.accounts import tasks as account_tasks
from apps.accounts import telegram as links
from apps.accounts.models import User
from apps.accounts.views import TELEGRAM_LINK_KEY
from apps.core import ratelimit, support
from apps.core import telegram as telegram_api
from apps.core import telegram_emoji as emoji

pytestmark = pytest.mark.django_db(transaction=True)


# The rich message tags the bot writes. Telegram refuses a message with any other tag, or
# with one left open, and the customer's press would draw nothing.
RICH_TAGS = {
    "a",
    "aside",
    "b",
    "blockquote",
    "caption",
    "code",
    "details",
    "footer",
    "h2",
    "h4",
    "hr",
    "mark",
    "p",
    "summary",
    "table",
    "td",
    "tg-button",
    "tg-button-row",
    "tg-time",
    "th",
    "tr",
    "video",
}
VOID_RICH_TAGS = {"hr"}


def framed(text, buttons=(), *, success=False):
    """The frame of every bot screen: a rich message that opens with an optional hero clip
    and its emoji and title as a heading, with balanced tags Telegram accepts and at most
    two buttons per row. At most one button is coloured."""
    heading_text = text.removeprefix(f"{telegram_api.HERO_VIDEO_TAG}\n")
    assert re.match(r"<h2>[^\w<]+ [^<]+</h2>", heading_text), text[:100]
    opened = []
    for closing, tag, self_closing in re.findall(r"<(/?)([\w-]+)(?:[^>]*?)(/?)>", text):
        assert tag in RICH_TAGS, tag
        if tag in VOID_RICH_TAGS or self_closing:
            continue
        if closing:
            assert opened and opened.pop() == tag, tag
        else:
            opened.append(tag)
    assert not opened, opened
    assert all(len(row) <= 2 for row in buttons)
    inline_styles = re.findall(r'<tg-button\b[^>]*\bstyle="([^"]+)"', text)
    styles = [button["style"] for row in buttons for button in row if "style" in button]
    all_styles = styles + inline_styles
    assert len(all_styles) <= 1 and set(all_styles) <= (
        {"success"} if success else {"primary"}
    ), all_styles


def body(payload):
    """A sent or edited screen's text: a rich message's HTML, which every screen is."""
    assert payload["rich_message"]["is_rtl"] is True
    return payload["rich_message"]["html"]


def shown(calls):
    """Every screen the bot drew: (text, buttons) of each message sent or edited."""
    return [
        (body(payload), payload.get("reply_markup", {}).get("inline_keyboard", []))
        for method, payload in calls
        if method in ("sendRichMessage", "editMessageText")
    ]


def account_button(text, settings):
    url = settings.SITE_URL + reverse("account") + "#telegram"
    return {"text": text, "url": url, "style": "primary"}


TOKEN = "123456789:AAEexampleSECRETexampleSECRETexample12"  # noqa: S105  # nosec B105
POLL_LOCK = f"{HUEY.name}.lock.telegram-updates"
# Collection imports this module before any test runs a poll, so this records what a
# freshly started worker sees: run_huey imports the tasks, then flushes the locks it knows.
REGISTERED_AT_IMPORT = POLL_LOCK in HUEY._locks


@pytest.fixture
def bot(settings, monkeypatch):
    settings.TELEGRAM_BOT_TOKEN = TOKEN
    settings.TELEGRAM_BOT_USERNAME = "premshop_test_bot"
    calls = []

    def call(method, payload, *, timeout=5, files=None):
        calls.append((method, payload))
        return {"message_id": 99} if method != "answerCallbackQuery" else True

    monkeypatch.setattr(telegram_api, "call", call)
    return calls


@pytest.fixture
def user():
    return User.objects.create_user("buyer@example.test")


def start(text, *, chat_type="private", telegram_id=555, username="buyer_tg"):
    sender = {"id": telegram_id, "username": username, "first_name": "B"}
    chat = {"id": telegram_id if chat_type == "private" else -100, "type": chat_type}
    return {
        "update_id": 1,
        "message": {"message_id": 10, "chat": chat, "from": sender, "text": text},
    }


def press(data, *, chat_type="private", telegram_id=555, username="buyer_tg"):
    sender = {"id": telegram_id, "username": username, "first_name": "B"}
    chat = {"id": telegram_id if chat_type == "private" else -100, "type": chat_type}
    return {
        "update_id": 2,
        "callback_query": {
            "id": "callback-1",
            "from": sender,
            "message": {"message_id": 11, "chat": chat},
            "data": data,
        },
    }


def last_sent(bot):
    """The bot's last message, past the deletion of the customer's own command."""
    return next(call for call in reversed(bot) if call[0] != "deleteMessage")


def mailed():
    """The mail that went out, once the worker has done what was queued."""
    while (task := HUEY.dequeue()) is not None:
        HUEY.execute(task)
    return mail.outbox


def linked(user, telegram_id=555, username="buyer_tg"):
    User.objects.filter(pk=user.pk).update(
        telegram_id=telegram_id, telegram_username=username, telegram_linked_at=timezone.now()
    )


def test_start_shows_the_masked_email_and_keeps_the_token(bot, user):
    token = links.start_link(user)
    links.handle_update(start(f"/start {token}"))
    method, payload = last_sent(bot)
    assert method == "sendRichMessage" and payload["chat_id"] == 555
    assert f"<th>{emoji.ACCOUNT} حساب کاربری</th><td><code>b•••@example.test</code></td>" in body(
        payload
    )
    assert user.email not in body(payload)
    # The one green button in the bot: the customer's own yes.
    framed(body(payload), payload["reply_markup"]["inline_keyboard"], success=True)
    assert payload["reply_markup"]["inline_keyboard"] == [
        [
            {
                "text": f"{emoji.CONFIRM} تأیید اتصال",
                "callback_data": f"link:{token}",
                "style": "success",
            }
        ]
    ]
    assert links.link_owner(token) == user


def test_a_confirmed_link_offers_its_settings_and_opens_the_panel_beneath(bot, user, settings):
    links.handle_update(press(f"link:{links.start_link(user)}"))
    (linked_text, linked_buttons), (panel_text, panel_buttons) = shown(bot)
    framed(linked_text, linked_buttons)
    assert "تلگرام به حساب کاربری PremShop شما وصل شد" in linked_text
    assert linked_buttons == [
        [
            {
                "text": f"{emoji.LINK} مدیریت اتصال",
                "url": settings.SITE_URL + reverse("account") + "#telegram",
            }
        ]
    ]
    assert bot[1] == (
        "answerCallbackQuery",
        {"callback_query_id": "callback-1", "text": "تلگرام وصل شد."},
    )
    assert bot[-2][0] == "sendRichMessage"
    assert bot[-2][1]["message_effect_id"] == telegram_api.CONFETTI_EFFECT_ID
    assert bot[-1] == ("deleteMessage", {"chat_id": 555, "message_id": 11})
    assert panel_buttons[0][0]["callback_data"] == "p:l:unpaid"
    assert cache.get("telegram-panel:555") == 99


def test_confirm_links_once_and_emails_the_holder(bot, user):
    token = links.start_link(user)
    links.handle_update(press(f"link:{token}"))
    user.refresh_from_db()
    assert (user.telegram_id, user.telegram_username) == (555, "buyer_tg")
    assert user.telegram_linked_at is not None
    assert [method for method, _ in bot] == [
        "editMessageText",
        "answerCallbackQuery",
        "sendRichMessage",
        "deleteMessage",
    ]
    # A slow mail server must not keep the bot from its other customers: the worker mails.
    assert mail.outbox == []
    assert len(mailed()) == 1 and mail.outbox[0].to == [user.email]
    assert "@buyer_tg" in mail.outbox[0].body and token not in mail.outbox[0].body
    assert links.link_owner(token) is None
    links.handle_update(press(f"link:{token}", telegram_id=777, username="someone_else"))
    assert User.objects.get(pk=user.pk).telegram_id == 555
    assert not User.objects.filter(telegram_id=777).exists()


def test_the_alert_never_names_a_telegram_by_its_display_name(bot, user):
    # A display name is free text: a scammer can call theirs «پشتیبانی رسمی PremShop».
    links.confirm_link(links.start_link(user), {"id": 555, "first_name": "پشتیبانی رسمی PremShop"})
    [message] = mailed()
    for part in (message.body, message.alternatives[0][0]):
        assert "رسمی" not in part and "555" in part


def test_relinking_the_same_telegram_sends_no_second_email(bot, user):
    links.confirm_link(links.start_link(user), {"id": 555, "username": "buyer_tg"})
    links.confirm_link(links.start_link(user), {"id": 555, "username": "buyer_tg"})
    assert len(mailed()) == 1


def test_changes_from_the_account_page_have_a_daily_limit(bot, client, user):
    # Each change emails the account, and that mail draws on the sign-in codes' reserve.
    client.force_login(user)
    url = reverse("account-telegram")
    for _ in range(ratelimit.TELEGRAM_CHANGES_PER_ACCOUNT.times):
        client.post(url, {"action": "link"})
    issued = client.session["accounts.telegram_link"]
    refused = client.post(url, {"action": "link"}, follow=True)
    assert client.session["accounts.telegram_link"] == issued
    assert "در ۲۴ ساعت فقط ۵ بار" in refused.content.decode()
    # Unlinking is never refused: it is what the link alert tells a customer to do.
    linked(user)
    client.post(url, {"action": "unlink"})
    assert User.objects.get(pk=user.pk).telegram_id is None
    assert [message.to for message in mailed()] == [[user.email]]


def test_one_telegram_can_confirm_only_a_few_links_a_day(bot, user):
    for _ in range(ratelimit.TELEGRAM_CONFIRMS_PER_TELEGRAM.times):
        links.handle_update(press(f"link:{links.start_link(user)}"))
    token = links.start_link(user)
    bot.clear()
    links.handle_update(press(f"link:{token}"))
    assert "در هر ۲۴ ساعت بیشتر از ۵ بار" in body(dict(bot)["editMessageText"])
    framed(body(dict(bot)["editMessageText"]))
    assert links.link_owner(token) == user


def test_a_second_press_after_linking_says_it_is_already_linked(bot, user):
    token = links.start_link(user)
    links.handle_update(press(f"link:{token}"))
    bot.clear()
    links.handle_update(press(f"link:{token}"))
    assert bot == [
        ("answerCallbackQuery", {"callback_query_id": "callback-1", "text": "تلگرام وصل است."})
    ]


def test_a_cache_timeout_on_the_confirm_marker_still_shows_linked_and_opens_the_panel(
    bot, user, monkeypatch
):
    token = links.start_link(user)
    real_set = cache.set

    def flaky_set(key, value, *args, **kwargs):
        if str(key).startswith("telegram-link-done:"):
            raise TimeoutError("cache write timed out")
        return real_set(key, value, *args, **kwargs)

    monkeypatch.setattr(cache, "set", flaky_set)
    links.handle_update(press(f"link:{token}"))
    user.refresh_from_db()
    assert user.telegram_id == 555
    (linked_text, linked_buttons), (panel_text, panel_buttons) = shown(bot)
    framed(linked_text, linked_buttons)
    assert "تلگرام به حساب کاربری PremShop شما وصل شد" in linked_text
    assert panel_buttons[0][0]["callback_data"] == "p:l:unpaid"


def test_expired_link_for_another_account_says_expired_when_telegram_is_already_linked(
    bot, user, settings
):
    linked(user)
    other = User.objects.create_user("other-account@example.test")
    token = links.start_link(other)
    with time_machine.travel(timezone.now() + timedelta(minutes=11), tick=False):
        bot.clear()
        links.handle_update(press(f"link:{token}"))
    edited = dict(bot)["editMessageText"]
    text = body(edited)
    buttons = edited["reply_markup"]["inline_keyboard"]
    framed(text, buttons)
    assert "اعتبار لینک تمام شد" in text
    assert "از صفحه‌ی حساب کاربری لینک جدیدی بگیرید." in text
    assert "وصل است" not in text
    assert buttons == [[account_button(f"{emoji.LINK} دریافت لینک جدید", settings)]]
    user.refresh_from_db()
    other.refresh_from_db()
    assert user.telegram_id == 555 and other.telegram_id is None


@pytest.mark.parametrize("failing", ["queue", "mail"])
def test_a_link_stands_when_its_notice_cannot_go(bot, user, monkeypatch, caplog, failing):
    def broken(*args, **kwargs):
        raise ConnectionError(f"no answer for {user.email}")

    if failing == "queue":
        monkeypatch.setattr(account_tasks, "send_link_notice", broken)
    else:
        monkeypatch.setattr(links, "send_templated_email", broken)
    with caplog.at_level(logging.ERROR, logger="apps.accounts.telegram"):
        links.handle_update(press(f"link:{links.start_link(user)}"))
        assert mailed() == []
    assert User.objects.get(pk=user.pk).telegram_id == 555
    [record] = [r for r in caplog.records if r.name == links.logger.name]
    assert f"user {user.pk}: ConnectionError" in record.getMessage()
    assert user.email not in record.getMessage()


def test_an_expired_or_made_up_token_links_nothing(bot, user, settings):
    token = links.start_link(user)
    with time_machine.travel(timezone.now() + timedelta(minutes=11), tick=False):
        assert links.link_owner(token) is None
        links.handle_update(press(f"link:{token}"))
    links.handle_update(press("link:made-up-token"))
    links.handle_update(start("/start made-up-token"))
    assert User.objects.filter(telegram_id__isnull=False).count() == 0
    screens = shown(bot)
    assert len(screens) == 3
    # No confirm button: only the way back to the account page for a new link.
    for _, buttons in screens:
        assert buttons == [[account_button(f"{emoji.LINK} دریافت لینک جدید", settings)]]


def test_a_newer_token_kills_the_older_one(bot, user):
    older = links.start_link(user)
    newer = links.start_link(user)
    assert links.link_owner(older) is None
    assert links.confirm_link(older, {"id": 555, "username": "buyer_tg"}) is None
    assert links.confirm_link(newer, {"id": 555, "username": "buyer_tg"}) == user


def test_after_a_double_click_only_the_latest_token_links(bot, user):
    first = links.start_link(user)
    second = links.start_link(user)
    # Two clicks at once: the second issue ran before the first was stored, so nothing
    # deleted the first token's record. Only the account's current token may count.
    cache.set(links._record_key(first), user.pk)
    assert links.link_owner(first) is None
    assert links.confirm_link(first, {"id": 555, "username": "buyer_tg"}) is None
    assert links.confirm_link(second, {"id": 555, "username": "buyer_tg"}) == user


def test_of_two_confirms_on_one_token_exactly_one_links(bot, user):
    token = links.start_link(user)
    first = links.confirm_link(token, {"id": 555, "username": "first"})
    second = links.confirm_link(token, {"id": 777, "username": "second"})
    assert first == user and second is None
    assert User.objects.get(pk=user.pk).telegram_id == 555


def test_a_telegram_linked_elsewhere_moves_and_its_old_account_is_told(bot, user):
    earlier = User.objects.create_user("earlier@example.test")
    linked(earlier)
    assert links.confirm_link(links.start_link(user), {"id": 555, "username": "buyer_tg"}) == user
    earlier.refresh_from_db()
    assert earlier.telegram_id is None and earlier.telegram_username == ""
    assert User.objects.get(pk=user.pk).telegram_id == 555
    assert sorted(message.to[0] for message in mailed()) == sorted([earlier.email, user.email])


@pytest.mark.parametrize("text", ["/start", "سلام، سفارشم کی می‌رسد؟"])
def test_anything_else_gets_a_pointer_to_the_account_page(bot, user, settings, text):
    links.handle_update(start(text))
    method, payload = last_sent(bot)
    assert method == "sendRichMessage"
    buttons = payload["reply_markup"]["inline_keyboard"]
    framed(body(payload), buttons)
    # What the bot is for, then the three steps of linking, each named by its button's label.
    for number in "۱۲۳":
        assert f"<p>{number}. " in body(payload)
    for label in ("«اتصال تلگرام»", "«باز کردن تلگرام»", "«شروع»", "«تأیید اتصال»"):
        assert label in body(payload)
    support_url = support.details()["telegram_url"]
    assert "پیام‌هایی که اینجا می‌نویسید به دست ما نمی‌رسد." in body(payload)
    assert f'به <a href="{support_url}">پشتیبانی</a> پیام بدهید.' in body(payload)
    assert buttons == [
        [account_button(f"{emoji.LINK} اتصال حساب", settings)],
        [
            {"text": f"{emoji.BUY} خرید از سایت", "url": settings.SITE_URL + reverse("home")},
            {"text": f"{emoji.SUPPORT} پشتیبانی", "url": support_url},
        ],
    ]
    assert User.objects.get(pk=user.pk).telegram_id is None


def test_a_repeated_start_leaves_one_pointer_and_no_commands(bot, user):
    links.handle_update(start("/start"))
    links.handle_update(start("/start"))
    sent = [method for method, _ in bot if method == "sendRichMessage"]
    deleted = sorted(payload["message_id"] for method, payload in bot if method == "deleteMessage")
    # Both commands (message 10) go, and the first pointer (99) once the second is sent.
    assert len(sent) == 2 and deleted == [10, 10, 99]


def test_a_session_signed_in_long_ago_signs_in_again_before_it_links(bot, client, user):
    """A linked Telegram receives sign-in codes: a session left open on a shared phone must
    not add the next holder's Telegram as a way back into the account."""
    with time_machine.travel(timezone.now(), tick=False) as clock:
        client.force_login(user)
        clock.shift(11 * 60)
        response = client.post(reverse("account-telegram"), {"action": "link"}, follow=True)

    assert TELEGRAM_LINK_KEY not in client.session
    assert "_auth_user_id" not in client.session
    assert response.redirect_chain[0][0] == (
        reverse("login-code") + "?" + urlencode({"next": reverse("account") + "#telegram"})
    )
    assert "برای اتصال تلگرام، یک بار دیگر وارد حساب کاربری شوید." in response.content.decode()


def test_a_fresh_sign_in_links_at_once(bot, client, user):
    with time_machine.travel(timezone.now(), tick=False) as clock:
        client.force_login(user)
        clock.shift(9 * 60)
        client.post(reverse("account-telegram"), {"action": "link"})

    assert links.link_owner(client.session[TELEGRAM_LINK_KEY]) == user


def test_the_waiting_page_can_ask_whether_the_link_went_through(bot, client, user):
    client.force_login(user)
    state = reverse("account-telegram-state")
    assert client.get(state).json() == {"state": "unlinked"}
    client.post(reverse("account-telegram"), {"action": "link"})
    waiting = client.get(state)
    assert waiting.json() == {"state": "waiting"}
    assert "no-store" in waiting["Cache-Control"]
    assert f'data-telegram-wait="{state}"' in client.get(reverse("account")).content.decode()
    links.confirm_link(client.session[TELEGRAM_LINK_KEY], {"id": 555, "username": "buyer_tg"})
    assert client.get(state).json() == {"state": "linked"}
    assert "data-telegram-wait" not in client.get(reverse("account")).content.decode()


@pytest.mark.parametrize("replace", [False, True])
def test_a_failed_confirm_ends_only_its_own_wait(bot, client, user, monkeypatch, replace):
    client.force_login(user)
    start = reverse("account-telegram")
    state = reverse("account-telegram-state")
    client.post(start, {"action": "link"})
    token = client.session[TELEGRAM_LINK_KEY]

    def fail_before_save():
        assert client.get(state).json() == {"state": "waiting"}
        if replace:
            client.post(start, {"action": "link"})
        raise OperationalError("the account could not be saved")

    monkeypatch.setattr(links, "transaction", SimpleNamespace(atomic=fail_before_save))
    with pytest.raises(OperationalError):
        links.confirm_link(token, {"id": 555})

    assert links.link_owner(token) is None
    if replace:
        newer = client.session[TELEGRAM_LINK_KEY]
        assert newer != token
        assert links.link_owner(newer) == user
        assert client.get(state).json() == {"state": "waiting"}
    else:
        assert client.get(state).json() == {"state": "unlinked"}


def test_a_link_left_to_expire_ends_the_wait(bot, client, user):
    client.force_login(user)
    client.post(reverse("account-telegram"), {"action": "link"})
    with time_machine.travel(timezone.now() + timedelta(seconds=links.LINK_SECONDS + 1)):
        assert client.get(reverse("account-telegram-state")).json() == {"state": "unlinked"}


def test_the_link_state_is_the_signed_in_customers_own_and_read_only(client, user):
    state = reverse("account-telegram-state")
    assert client.get(state).status_code == 302
    client.force_login(user)
    assert client.post(state).status_code == 405


def test_groups_and_channels_link_nothing(bot, user):
    token = links.start_link(user)
    links.handle_update(start(f"/start {token}", chat_type="group"))
    links.handle_update(press(f"link:{token}", chat_type="supergroup"))
    links.handle_update({"update_id": 3, "channel_post": {"chat": {"id": -5, "type": "channel"}}})
    assert bot == []
    assert links.link_owner(token) == user


def test_unlink_needs_a_post_from_the_signed_in_holder(bot, client, user):
    other = User.objects.create_user("other@example.test")
    linked(user)
    linked(other, telegram_id=777, username="other_tg")
    url = reverse("account-telegram")
    anonymous = client.post(url, {"action": "unlink"})
    assert anonymous.status_code == 302 and "/login/" in anonymous["Location"]
    client.force_login(user)
    assert client.get(url).status_code == 405
    assert client.post(url, {"action": "unlink"}).status_code == 302
    user.refresh_from_db()
    other.refresh_from_db()
    assert user.telegram_id is None and user.telegram_linked_at is None
    assert other.telegram_id == 777
    assert [message.to for message in mailed()] == [[user.email]]


def test_the_account_page_moves_through_its_three_states(bot, client, user, settings):
    client.force_login(user)
    page = client.get(reverse("account")).content.decode()
    assert "اتصال تلگرام" in page and "t.me/premshop_test_bot" not in page
    client.post(reverse("account-telegram"), {"action": "link"})
    token = client.session["accounts.telegram_link"]
    page = client.get(reverse("account")).content.decode()
    assert f"https://t.me/premshop_test_bot?start={token}" in page
    assert f"/start {token}" in page
    links.confirm_link(token, {"id": 555, "username": "buyer_tg"})
    page = client.get(reverse("account")).content.decode()
    assert "@buyer_tg" in page and "قطع اتصال" in page and token not in page
    settings.TELEGRAM_BOT_TOKEN = ""
    page = client.get(reverse("account")).content.decode()
    assert "اتصال تلگرام" not in page and "قطع اتصال" not in page


def test_the_poll_keeps_its_place_and_survives_a_bad_update(bot, monkeypatch, caplog):
    offsets = []

    def get_updates(offset, timeout):
        offsets.append(offset)
        return [{"update_id": number} for number in (5, 6) if number >= (offset or 0)]

    handled = []

    def handle(update):
        if update["update_id"] == 5:
            raise KeyError(f"broken update {TOKEN}")
        handled.append(update["update_id"])

    monkeypatch.setattr(telegram_api, "get_updates", get_updates)
    monkeypatch.setattr(links, "handle_update", handle)
    with caplog.at_level(logging.INFO):
        assert [links.poll(seconds=0) for _ in range(3)] == [1, 1, 0]
    assert handled == [6] and offsets == [None, 6, 7]
    assert "KeyError" in caplog.text and TOKEN not in caplog.text


def test_a_message_that_meets_a_restarting_database_is_answered_later(bot, monkeypatch):
    handled = []

    def handle(update):
        handled.append((update["update_id"], User.objects.count()))

    monkeypatch.setattr(
        telegram_api,
        "get_updates",
        lambda offset, timeout: [{"update_id": number} for number in (5, 6) if number >= offset],
    )
    monkeypatch.setattr(links, "handle_update", handle)
    cache.set(links.OFFSET_KEY, 5, timeout=None)
    connection.ensure_connection()
    kept = connection.connection.info.backend_pid
    other = connection.copy()
    try:
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [kept])
    finally:
        other.close()

    with pytest.raises(OperationalError):
        links.poll(seconds=0)
    assert cache.get(links.OFFSET_KEY) == 5
    close_old_connections()  # as the worker does after every task
    assert [links.poll(seconds=0) for _ in range(2)] == [1, 1]
    assert handled == [(5, 0), (6, 0)]


def test_a_slow_poll_ends_on_time_and_the_next_one_takes_the_rest(bot, monkeypatch):
    # A poll that ran on past its window was taken for a dead one, and a second poll
    # answered the same presses beside it.
    clock, handled = SimpleNamespace(now=0.0), []

    def handle(update):
        handled.append(update["update_id"])
        clock.now += 30

    waiting = [{"update_id": number} for number in range(1, 101)]
    monkeypatch.setattr(links, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(
        telegram_api, "get_updates", lambda offset, timeout: waiting[(offset or 1) - 1 :]
    )
    monkeypatch.setattr(links, "handle_update", handle)
    assert links.poll() == 2 and clock.now < account_tasks.STUCK_SECONDS
    assert links.poll() == 2
    assert handled == [1, 2, 3, 4]


def test_an_outage_logs_one_error_then_warnings_until_it_recovers(bot, monkeypatch, caplog):
    down = {"now": True}

    def get_updates(offset, timeout):
        if down["now"]:
            raise telegram_api.TelegramError(None)
        return []

    monkeypatch.setattr(telegram_api, "get_updates", get_updates)
    with caplog.at_level(logging.INFO, logger="apps.accounts.telegram"):
        links.poll(seconds=0)
        links.poll(seconds=0)
        down["now"] = False
        links.poll(seconds=0)
        down["now"] = True
        links.poll(seconds=0)
    assert [record.levelno for record in caplog.records] == [
        logging.ERROR,
        logging.WARNING,
        logging.INFO,
        logging.ERROR,
    ]
    assert TOKEN not in caplog.text


def test_the_cache_never_holds_a_live_token(bot, user):
    # Keys and values are readable in a Redis dump; the token is stored as an HMAC.
    token = links.start_link(user).encode()
    stored = cache._cache  # type: ignore[attr-defined]
    assert stored and all(token not in key.encode() + value for key, value in stored.items())


def test_a_reply_telegram_refuses_logs_a_warning_not_an_error(bot, monkeypatch, caplog):
    monkeypatch.setattr(telegram_api, "get_updates", lambda offset, timeout: [{"update_id": 9}])

    def refused(update):
        raise telegram_api.TelegramError(429, 3)

    monkeypatch.setattr(links, "handle_update", refused)
    with caplog.at_level(logging.INFO, logger="apps.accounts.telegram"):
        links.poll(seconds=0)
    assert [record.levelno for record in caplog.records] == [logging.WARNING]


def test_telegram_is_off_unless_a_test_turns_it_on(settings):
    # The local .env may hold the real bot token; a test must not depend on it.
    assert settings.TELEGRAM_BOT_TOKEN == ""


def test_without_a_token_the_poll_does_nothing(settings, monkeypatch):
    settings.TELEGRAM_BOT_TOKEN = ""
    monkeypatch.setattr(telegram_api, "get_updates", lambda offset, timeout: pytest.fail())
    assert links.poll(seconds=0) == 0


def queued_polls():
    return [task for task in HUEY.pending() if task.name.endswith("poll_telegram")]


@pytest.fixture
def polls(settings, monkeypatch):
    settings.TELEGRAM_BOT_TOKEN = TOKEN
    ran = []
    monkeypatch.setattr(links, "poll", lambda: ran.append(1) or 0)
    return ran


def test_a_killed_workers_lock_is_flushed_when_the_worker_starts(settings, polls):
    assert settings.HUEY["consumer"]["flush_locks"] is True
    assert REGISTERED_AT_IMPORT
    # A worker killed mid-poll never runs the lock's release.
    HUEY.put_if_empty(POLL_LOCK, "1")
    assert account_tasks.poll_telegram.call_local() == 0
    assert (polls, queued_polls()) == ([], [])
    HUEY.flush_locks()  # what run_huey's consumer runs as it starts
    account_tasks.poll_telegram.call_local()
    assert polls == [1]


@pytest.mark.parametrize("started", [None, -account_tasks.STUCK_SECONDS - 1])
def test_a_lock_with_no_poll_behind_it_is_reported_and_cleared(polls, caplog, started):
    # Its release can fail (the store down as a poll ends), leaving the lock to nobody.
    HUEY.put_if_empty(POLL_LOCK, "1")
    if started is not None:
        cache.set(account_tasks.STARTED_KEY, time.time() + started, timeout=None)
    with caplog.at_level(logging.ERROR, logger="apps.accounts.tasks"):
        assert account_tasks.poll_telegram.call_local() == 0
    assert "lock" in caplog.text and not HUEY.storage.has_data_for_key(POLL_LOCK)
    account_tasks.poll_telegram.call_local()
    assert polls == [1]


def test_a_live_poll_keeps_its_lock(polls, caplog):
    HUEY.put_if_empty(POLL_LOCK, "1")
    cache.set(account_tasks.STARTED_KEY, time.time(), timeout=None)
    with caplog.at_level(logging.WARNING, logger="apps.accounts.tasks"):
        assert account_tasks.poll_telegram.call_local() == 0
    assert HUEY.storage.has_data_for_key(POLL_LOCK)
    assert (caplog.records, polls) == ([], [])


def test_each_poll_queues_the_next_once_its_lock_is_free(polls, monkeypatch):
    held = []
    enqueue = HUEY.enqueue

    def watched(task):
        held.append(HUEY.storage.has_data_for_key(POLL_LOCK))
        return enqueue(task)

    monkeypatch.setattr(HUEY, "enqueue", watched)
    account_tasks.poll_telegram.call_local()
    assert len(queued_polls()) == 1
    # Queued while still held, the next poll could start, find the lock and give up.
    assert held == [False]


def test_a_failed_poll_leaves_the_retry_to_the_minute_run(bot, monkeypatch):
    # An outage must not turn the chain into a loop that fails as fast as it can.
    def down(offset, timeout):
        raise telegram_api.TelegramError(None)

    monkeypatch.setattr(telegram_api, "get_updates", down)
    account_tasks.poll_telegram.call_local()
    assert queued_polls() == []


def test_without_a_token_no_poll_is_queued():
    account_tasks.poll_telegram.call_local()
    assert queued_polls() == []


def test_start_isolates_the_half_hidden_number_left_to_right(bot, user):
    # Without the isolate marks Telegram draws the two halves in the wrong order.
    User.objects.filter(pk=user.pk).update(phone="09123456789")
    user.refresh_from_db()
    links.handle_update(start(f"/start {links.start_link(user)}"))
    text = body(last_sent(bot)[1])
    assert "\N{LEFT-TO-RIGHT ISOLATE}۰۹۱۲•••۶۷۸۹\N{POP DIRECTIONAL ISOLATE}" in text
    assert "09123456789" not in text


def test_start_names_no_account_that_has_neither_number_nor_email(bot, user):
    token = links.start_link(user)
    User.objects.filter(pk=user.pk).update(phone=None, email="")
    links.handle_update(start(f"/start {token}"))
    payload = last_sent(bot)[1]
    framed(body(payload), payload["reply_markup"]["inline_keyboard"], success=True)
    assert "<code>" not in body(payload) and "•••" not in body(payload)


@pytest.mark.parametrize("linked", [True, False])
def test_disconnecting_also_cancels_a_link_that_is_still_open(bot, user, linked):
    if linked:
        links.confirm_link(links.start_link(user), {"id": 555, "username": "buyer_tg"})
    waiting = links.start_link(user)

    links.unlink(User.objects.get(pk=user.pk))

    assert links.confirm_link(waiting, {"id": 777, "username": "other"}) is None
    assert User.objects.get(pk=user.pk).telegram_id is None


def test_signing_out_everywhere_cancels_a_link_that_is_still_open(bot, client, user):
    waiting = links.start_link(user)
    client.force_login(user)

    client.post(reverse("logout"), {"everywhere": "1"})

    assert links.confirm_link(waiting, {"id": 777, "username": "other"}) is None
