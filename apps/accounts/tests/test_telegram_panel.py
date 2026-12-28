from types import SimpleNamespace

import pytest
from django.urls import reverse

from apps.accounts import telegram as links
from apps.accounts.models import User
from apps.accounts.tests.test_telegram_link import TOKEN, body, framed, press, shown, start
from apps.core import ratelimit, support
from apps.core import telegram as telegram_api

pytestmark = pytest.mark.django_db(transaction=True)

QUIET = {"answerCallbackQuery", "deleteMessage", "editMessageReplyMarkup", "setMyCommands"}


@pytest.fixture
def bot(settings, monkeypatch):
    settings.TELEGRAM_BOT_TOKEN = TOKEN
    settings.TELEGRAM_BOT_USERNAME = "premshop_test_bot"
    fake = SimpleNamespace(calls=[], failing=set(), ids=iter(range(100, 200)))

    def call(method, payload, *, timeout=5, files=None):
        fake.calls.append((method, payload))
        if method in fake.failing:
            raise telegram_api.TelegramError(400)
        return True if method in QUIET else {"message_id": next(fake.ids)}

    monkeypatch.setattr(telegram_api, "call", call)
    return fake


@pytest.fixture
def linked():
    user = User.objects.create_user("panel@example.test")
    User.objects.filter(pk=user.pk).update(telegram_id=555)
    return user


def methods(bot):
    return [method for method, _ in bot.calls]


def test_start_from_a_linked_telegram_opens_the_panel_and_clears_the_command(bot, linked):
    links.handle_update(start("/start"))
    (send, sent), (delete, deleted) = bot.calls
    assert send == "sendRichMessage" and "اتصال حساب در سایت" not in body(sent)
    assert sent["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "p:l:unpaid"
    # The customer's own command goes too: the chat keeps the panel and the notices.
    assert (delete, deleted) == ("deleteMessage", {"chat_id": 555, "message_id": 10})


def test_typed_text_opens_the_panel_and_is_left_alone(bot, linked):
    links.handle_update(start("سلام، سفارشم کی می‌رسد؟"))
    assert methods(bot) == ["sendRichMessage"]


def test_a_new_panel_retires_the_old_one(bot, linked):
    links.handle_update(start("/start"))
    links.handle_update(start("/start"))
    assert ("deleteMessage", {"chat_id": 555, "message_id": 100}) in bot.calls


def test_an_old_panel_past_the_deletion_window_loses_its_buttons(bot, linked):
    links.handle_update(start("/start"))
    bot.failing.add("deleteMessage")
    links.handle_update(start("/start"))
    assert (
        "editMessageReplyMarkup",
        {"chat_id": 555, "message_id": 100, "reply_markup": {"inline_keyboard": []}},
    ) in bot.calls


def test_a_press_redraws_the_panel_then_answers(bot, linked):
    # The customer sees the new screen after one round trip to Telegram, not two: the edit
    # replaces the pressed button, and the answer after it only clears Telegram's wait.
    links.handle_update(press("p:l:current"))
    (edit, edited), (answer, _) = bot.calls
    assert (edit, answer) == ("editMessageText", "answerCallbackQuery")
    assert edited["message_id"] == 11 and "در جریان" in body(edited)
    assert edited["reply_markup"]["inline_keyboard"][-1][0]["callback_data"] == "p:home"


def test_a_refused_redraw_still_answers_the_press(bot, linked):
    bot.failing.add("editMessageText")
    with pytest.raises(telegram_api.TelegramError):
        links.handle_update(press("p:l:current"))
    assert methods(bot) == ["editMessageText", "answerCallbackQuery"]


def pointer_only(screens, settings):
    """The visitor's reply and nothing of a panel: no button that opens an order or a list."""
    for text, buttons in screens:
        framed(text, buttons)
        assert not any("callback_data" in button for row in buttons for button in row)
        urls = [button["url"] for row in buttons for button in row]
        assert settings.SITE_URL + reverse("account") + "#telegram" in urls


def test_a_press_from_a_telegram_no_longer_linked_shows_no_account(bot, linked, settings):
    links.handle_update(start("/start"))
    User.objects.filter(pk=linked.pk).update(telegram_id=None)
    links.handle_update(press("p:l:current"))
    assert bot.calls[-2][0] == "editMessageText"
    pointer_only(shown(bot.calls[-2:]), settings)


def test_a_deactivated_account_shows_nothing(bot, linked, settings):
    User.objects.filter(pk=linked.pk).update(is_active=False)
    links.handle_update(start("/start"))
    links.handle_update(press("p:l:current"))
    screens = shown(bot.calls)
    assert len(screens) == 2
    # Both get the pointer to the account page, never a panel.
    pointer_only(screens, settings)


def test_one_telegrams_spent_limit_leaves_another_alone(bot, linked):
    other = User.objects.create_user("panel-two@example.test")
    User.objects.filter(pk=other.pk).update(telegram_id=777)
    for _ in range(ratelimit.TELEGRAM_PANEL_PRESSES.times):
        links.handle_update(press("p:home"))
    bot.calls.clear()
    links.handle_update(press("p:l:current", telegram_id=777))
    assert methods(bot) == ["editMessageText", "answerCallbackQuery"]


@pytest.mark.parametrize("data", ["p:l:current", "link:dead"])
@pytest.mark.parametrize("presser", [555, 888])
def test_every_kind_of_press_is_limited_per_telegram(bot, linked, data, presser):
    # 888 is linked to no account. One poll loop serves everybody: past the limit a press is
    # told to wait once, and then costs no call at all.
    for _ in range(ratelimit.TELEGRAM_PANEL_PRESSES.times):
        links.handle_update(press(data, telegram_id=presser))
    bot.calls.clear()
    links.handle_update(press(data, telegram_id=presser))
    links.handle_update(press(data, telegram_id=presser))
    assert methods(bot) == ["answerCallbackQuery"] and bot.calls[0][1]["text"]


def test_a_spent_limit_stops_messages_opening_panels(bot, linked):
    # Each panel costs queries and Telegram calls: a scripted /start loop must not keep the
    # one poll loop busy while other customers wait.
    for _ in range(ratelimit.TELEGRAM_PANEL_PRESSES.times):
        links.handle_update(press("p:home"))
    bot.calls.clear()
    links.handle_update(start("/start"))
    assert bot.calls == []


def test_a_late_answer_still_redraws_the_panel(bot, linked):
    # After an outage a press is answered past Telegram's window: the answer fails, the edit
    # must not.
    bot.failing.add("answerCallbackQuery")
    links.handle_update(press("p:l:current"))
    assert methods(bot) == ["editMessageText", "answerCallbackQuery"]


def test_a_late_answer_still_links_and_says_so(bot):
    user = User.objects.create_user("late-confirm@example.test")
    token = links.start_link(user)
    bot.failing.add("answerCallbackQuery")
    links.handle_update(press(f"link:{token}"))
    assert methods(bot) == [
        "editMessageText",
        "answerCallbackQuery",
        "sendRichMessage",
        "deleteMessage",
    ]
    assert User.objects.get(pk=user.pk).telegram_id == 555


def test_a_refused_redraw_after_a_link_still_opens_the_panel(bot):
    # A 429 or a timeout on the edit: the link stands, so the customer still gets the panel.
    user = User.objects.create_user("refused-edit@example.test")
    token = links.start_link(user)
    bot.failing.add("editMessageText")
    with pytest.raises(telegram_api.TelegramError):
        links.handle_update(press(f"link:{token}"))
    assert methods(bot) == [
        "editMessageText",
        "answerCallbackQuery",
        "sendRichMessage",
        "deleteMessage",
    ]
    assert User.objects.get(pk=user.pk).telegram_id == 555


def test_a_failed_panel_send_leaves_the_link_note(bot):
    user = User.objects.create_user("refused-panel@example.test")
    token = links.start_link(user)
    bot.failing.add("sendRichMessage")
    with pytest.raises(telegram_api.TelegramError):
        links.handle_update(press(f"link:{token}"))

    assert "وصل شد" in body(bot.calls[0][1])
    assert bot.calls[1][1]["text"] == "تلگرام وصل شد."
    assert "deleteMessage" not in methods(bot)
    assert User.objects.get(pk=user.pk).telegram_id == 555


def test_a_second_press_on_a_deleted_link_note_does_not_log_a_failure(bot, monkeypatch, caplog):
    user = User.objects.create_user("repeated-confirm@example.test")
    update = press(f"link:{links.start_link(user)}")
    links.handle_update(update)
    bot.calls.clear()
    bot.failing.add("editMessageText")
    monkeypatch.setattr(telegram_api, "get_updates", lambda offset, timeout: [update])
    links.poll(seconds=0)

    assert "telegram reply" not in caplog.text
    assert [
        payload["text"] for method, payload in bot.calls if method == "answerCallbackQuery"
    ] == ["تلگرام وصل است."]


def test_panel_presses_in_a_group_do_nothing(bot, linked):
    links.handle_update(press("p:l:current", chat_type="group"))
    assert bot.calls == []


def test_the_bot_lists_its_command_once_a_day_and_retries_a_refusal(bot, monkeypatch):
    monkeypatch.setattr(telegram_api, "get_updates", lambda offset, timeout: [])
    bot.failing.add("setMyCommands")
    links.poll(seconds=0)
    bot.failing.clear()
    links.poll(seconds=0)
    links.poll(seconds=0)
    sent = [payload for method, payload in bot.calls if method == "setMyCommands"]
    assert len(sent) == 2
    assert sent[-1] == {
        "commands": [
            {"command": "start", "description": links.COMMAND},
            {"command": "orders", "description": links.ORDERS_COMMAND},
            {"command": "support", "description": links.SUPPORT_COMMAND},
        ],
        "scope": {"type": "all_private_chats"},
    }


def test_orders_and_support_commands_open_their_screens(bot, linked):
    links.handle_update(start("/orders"))
    send_method, send_payload = bot.calls[0]
    assert send_method == "sendRichMessage" and "در جریان" in body(send_payload)
    assert telegram_api.HERO_VIDEO_TAG not in body(send_payload)

    bot.calls.clear()
    links.handle_update(start("/support"))
    support_method, support_payload = bot.calls[0]
    assert support_method == "sendRichMessage"
    framed(body(support_payload), support_payload["reply_markup"]["inline_keyboard"])
    assert support.details()["hours"] in body(support_payload)
    assert support_payload["reply_markup"]["inline_keyboard"][-1][0]["callback_data"] == "p:home"

    bot.calls.clear()
    links.handle_update(press("p:support"))
    edit_method, edit_payload = bot.calls[0]
    assert edit_method == "editMessageText" and support.details()["hours"] in body(edit_payload)


def test_hero_400_falls_back_to_plain_rich_message(bot, linked, monkeypatch):
    calls = []

    def fail_media(method, payload, *, timeout=5, files=None):
        calls.append((method, payload, files))
        if payload.get("rich_message", {}).get("media"):
            raise telegram_api.TelegramError(400)
        return {"message_id": 150}

    monkeypatch.setattr(telegram_api, "call", fail_media)
    links.handle_update(start("/start"))
    send_calls = [(m, p) for m, p, _ in calls if m == "sendRichMessage"]
    assert len(send_calls) == 2
    assert "media" in send_calls[0][1]["rich_message"]
    assert "media" not in send_calls[1][1]["rich_message"]
    assert telegram_api.HERO_VIDEO_TAG not in send_calls[1][1]["rich_message"]["html"]


def test_not_modified_edit_keeps_cached_hero_and_does_not_fail(bot, linked, monkeypatch):
    from django.core.cache import cache

    _, _, _, cache_key = telegram_api.hero_payload("<h2>x</h2>")
    cache.set(cache_key, "CACHED-FID", timeout=60)
    calls = []

    def not_modified(method, payload, *, timeout=5, files=None):
        calls.append((method, payload))
        if method == "editMessageText":
            raise telegram_api.TelegramError(400, not_modified=True)
        return True

    monkeypatch.setattr(telegram_api, "call", not_modified)
    links.handle_update(press("p:home"))
    assert [m for m, _ in calls] == ["editMessageText", "answerCallbackQuery"]
    assert cache.get(cache_key) == "CACHED-FID"
