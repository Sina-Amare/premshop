import re
from types import SimpleNamespace

import pytest
from django.urls import reverse

from apps.accounts import telegram as links
from apps.accounts.models import User
from apps.accounts.services import SIGNED_IN_AT_KEY
from apps.core.tests.test_panel_session import browser_cookies

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [390, 1440])
def test_linking_shows_the_bot_link_and_the_typed_fallback(
    browser, live_server, client, settings, width, tmp_path
):
    from playwright.sync_api import expect

    settings.TELEGRAM_BOT_TOKEN = (
        "123456789:AAEexampleSECRETexampleSECRETexample12"  # noqa: S105  # nosec B105
    )
    settings.TELEGRAM_BOT_USERNAME = "premshop_test_bot"
    client.force_login(User.objects.create_user("telegram-ui@example.test"))
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    account = live_server.url + reverse("account")
    try:
        page.goto(account)
        page.get_by_role("button", name="اتصال تلگرام").click()
        # Answered in place: the address stays as it was, with no #telegram from a redirect.
        expect(page).to_have_url(account)
        opener = page.get_by_role("link", name="باز کردن تلگرام")
        expect(opener).to_have_attribute(
            "href", re.compile(r"^https://t\.me/premshop_test_bot\?start=[\w-]{22}$")
        )
        token = opener.get_attribute("href").rsplit("=", 1)[1]
        command = page.get_by_text(f"/start {token}")
        expect(command).to_be_visible()
        # Split over two lines, the command is easy to copy half of.
        assert command.evaluate("el => el.getClientRects().length") == 1
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=str(tmp_path / f"telegram-{width}.png"), full_page=True)
        expect(opener).to_have_attribute("target", "_blank")
        context.route("https://t.me/**", lambda route: route.fulfill(body="Telegram"))
        with context.expect_page() as opened:
            opener.click()
        popup = opened.value
        expect(popup).to_have_url(opener.get_attribute("href"))
        assert popup.evaluate("window.opener === null")
        popup.close()
        expect(page).to_have_url(account)
        # The swap replaced the sign-out form too; leaving still asks first (the owner's decision).
        page.get_by_role("button", name="خروج از حساب", exact=True).click()
        expect(page.get_by_role("dialog", name="از حساب کاربری خارج می‌شوید؟")).to_be_visible()
        expect(page).to_have_url(account)
    finally:
        context.close()


def test_linking_works_where_the_browser_names_no_submitter(browser, live_server, client, settings):
    """Safari before 15.4 leaves SubmitEvent.submitter empty, so action=link would never be sent."""
    from playwright.sync_api import expect

    settings.TELEGRAM_BOT_TOKEN = (
        "123456789:AAEexampleSECRETexampleSECRETexample12"  # noqa: S105  # nosec B105
    )
    settings.TELEGRAM_BOT_USERNAME = "premshop_test_bot"
    client.force_login(User.objects.create_user("telegram-old@example.test"))
    context = browser.new_context(viewport={"width": 390, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("account"))
        page.evaluate(
            "Object.defineProperty(SubmitEvent.prototype, 'submitter', {get: () => null})"
        )
        page.get_by_role("button", name="اتصال تلگرام").click()
        expect(page.get_by_role("link", name="باز کردن تلگرام")).to_be_visible()
    finally:
        context.close()


def test_a_refused_email_is_focused_where_it_is_said(browser, live_server, client):
    from playwright.sync_api import expect

    client.force_login(User.objects.create_user("profile-error@example.test"))
    context = browser.new_context(viewport={"width": 390, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("account"))
        page.evaluate("window.stayed = true")
        page.get_by_text("ویرایش ایمیل").click()
        form = page.locator("form.acct__form").first
        form.locator('input[name="email"]').fill("not-an-email")
        form.get_by_role("button", name="فرستادن کد به ایمیل").click()
        error = page.locator("form.acct__form .field__error").first
        expect(error).to_be_focused()
        assert page.evaluate("window.stayed") is True
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_the_page_waits_for_the_bot_to_finish_linking(
    browser, live_server, client, settings, monkeypatch, tmp_path, width
):
    from playwright.sync_api import expect

    settings.TELEGRAM_BOT_TOKEN = (
        "123456789:AAEexampleSECRETexampleSECRETexample12"  # noqa: S105  # nosec B105
    )
    settings.TELEGRAM_BOT_USERNAME = "premshop_test_bot"
    client.force_login(User.objects.create_user("telegram-wait@example.test"))
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("account"))
        page.get_by_role("button", name="اتصال تلگرام").click()
        opener = page.get_by_role("link", name="باز کردن تلگرام")
        token = opener.get_attribute("href").rsplit("=", 1)[1]
        page.evaluate("window.stayed = true")
        state = live_server.url + reverse("account-telegram-state")
        transaction = links.transaction

        def poll_before_save():
            with page.expect_response(state) as pending:
                pass
            assert pending.value.json() == {"state": "waiting"}
            return transaction.atomic()

        monkeypatch.setattr(
            links,
            "transaction",
            SimpleNamespace(atomic=poll_before_save, on_commit=transaction.on_commit),
        )
        links.confirm_link(token, {"id": 555, "username": "buyer_tg"})
        expect(page.get_by_text("@buyer_tg")).to_be_visible(timeout=10_000)
        expect(opener).to_have_count(0)
        assert page.evaluate("window.stayed") is True
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=str(tmp_path / f"telegram-linked-{width}.png"), full_page=True)
    finally:
        context.close()


@pytest.mark.parametrize("bot", [False, True])
def test_a_lone_account_panel_takes_the_whole_row_and_two_share_it(
    browser, live_server, client, settings, bot
):
    """With the bot switched off the support panel is the only one beside the form,
    and it sat in half the row with an empty column next to it."""
    settings.TELEGRAM_BOT_TOKEN = (
        "123456789:AAEexampleSECRETexampleSECRETexample12"
        if bot
        else ""  # noqa: S105  # nosec B105
    )
    settings.TELEGRAM_BOT_USERNAME = "premshop_test_bot" if bot else ""
    client.force_login(User.objects.create_user("lone-panel@example.test"))
    context = browser.new_context(viewport={"width": 1440, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("account"))
        row = page.locator(".acct-panels").bounding_box()["width"]
        panels = page.locator(".acct-panels > .acct-panel")
        assert panels.count() == (2 if bot else 1)
        widest = max(panels.nth(i).bounding_box()["width"] for i in range(panels.count()))
        assert widest > row - 1 if not bot else widest < row * 0.6
    finally:
        context.close()


@pytest.mark.parametrize(
    "action, said",
    [
        ("email", "ایمیل جدیدتان ذخیره نشد. یک بار دیگر وارد حساب کاربری شوید"),
        ("telegram", "برای اتصال تلگرام، یک بار دیگر وارد حساب کاربری شوید."),
    ],
)
def test_an_old_sign_in_is_told_why_it_signs_in_again(
    browser, live_server, client, settings, action, said
):
    """The page's script sends the form, and the notice must be left for the customer to read."""
    from playwright.sync_api import expect

    settings.TELEGRAM_BOT_TOKEN = "test-token"  # noqa: S105
    client.force_login(User.objects.create_user("before@gmail.com"))
    session = client.session
    session[SIGNED_IN_AT_KEY] = 0
    session.save()
    with browser.new_context(viewport={"width": 390, "height": 844}) as context:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.goto(live_server.url + reverse("account"))
        if action == "email":
            page.get_by_text("ویرایش ایمیل").click()
            page.locator("main input[name=email]:visible").fill("after@gmail.com")
            page.get_by_role("button", name="فرستادن کد به ایمیل").click()
        else:
            page.get_by_role("button", name="اتصال تلگرام", exact=True).click()
        page.wait_for_url("**/login/code/**")
        expect(page.locator("main [data-notice]")).to_contain_text(said)
