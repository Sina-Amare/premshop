"""The account's email in a real browser: shown, folded out, sent a code, saved in place."""

import re

import pytest
from django.core import mail
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.core.tests.test_accessibility_browser import RUN_AXE, SERIOUS, add_axe, context_for

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def scan(page):
    add_axe(page)
    found = [row for row in page.evaluate(RUN_AXE)["violations"] if row["impact"] in SERIOUS]
    assert not found, [(row["id"], [node["target"] for node in row["nodes"]]) for row in found]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("width", [320, 1440])
def test_an_email_is_changed_in_place_by_its_code(browser, live_server, settings, width):
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-15"
    old, new = "a.long.address.of.forty.letters.x@gmail.com", "new.buyer@gmail.com"
    user = User.objects.create_user(phone="09120000082", email=old)
    context = context_for(browser, live_server, width, user)
    page = context.new_page()
    card = page.locator("#account-email")
    try:
        page.goto(live_server.url + reverse("account"))
        expect(card).to_contain_text("تأیید نشده")
        # Saved, so it is read and not typed in until the customer asks to change it.
        expect(card.get_by_role("textbox")).to_have_count(0)
        scan(page)
        page.evaluate("window.stayed = true")
        card.get_by_text("ویرایش ایمیل").click()
        card.get_by_label("ایمیل جدید").fill(new)
        scan(page)
        card.get_by_role("button", name="فرستادن کد به ایمیل").click()
        # Not the step shown while it is being sent: that one names the address too.
        expect(card.get_by_role("status")).to_contain_text("فرستادیم")
        expect(card.get_by_role("status")).to_contain_text(new)
        # The code is typed next: its first box has the keyboard, and the notice is read with it.
        cells = card.locator(".otp__cell")
        expect(cells.first).to_be_focused()
        said = card.get_by_role("status").get_attribute("id")
        assert said in cells.first.get_attribute("aria-describedby")
        scan(page)
        code = re.match(r"\d{6}", mail.outbox[-1].subject)[0]
        page.keyboard.type("000000" if code != "000000" else "111111")
        expect(card.get_by_role("alert")).to_contain_text("کد اشتباه است")
        expect(cells.first).to_be_enabled()
        cells.first.focus()
        page.keyboard.type(code)
        expect(card).to_contain_text("تأیید شده")
        expect(card).to_contain_text(new)
        expect(page.get_by_role("status").first).to_contain_text("ایمیل تأیید و ذخیره شد.")
        assert page.evaluate("window.stayed") is True
        scan(page)
    finally:
        context.close()
    user.refresh_from_db()
    assert (user.email, user.email_confirmed) == (new, True)


def test_the_button_in_the_email_enters_the_code(browser, live_server, settings):
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-15"
    user = User.objects.create_user(phone="09120000083")
    context = context_for(browser, live_server, 390, user)
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("account"))
        page.get_by_label("ایمیل (اختیاری)").fill("new.buyer@gmail.com")
        page.get_by_role("button", name="فرستادن کد به ایمیل").click()
        expect(page.locator("#account-email [role=status]")).to_contain_text("فرستادیم")
        link = re.search(r"\S+/account/#code=\d{6}", mail.outbox[-1].body)[0]
        opened = context.new_page()
        opened.goto(live_server.url + link[link.index("/account/") :])
        expect(opened.locator("#account-email")).to_contain_text("تأیید شده")
        assert "code=" not in opened.url
    finally:
        context.close()
    user.refresh_from_db()
    assert user.email_confirmed


def test_an_old_code_in_the_address_is_not_sent_against_a_new_one(browser, live_server, settings):
    """The email's button opened in a browser that never asked, and the customer asks there."""
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-15"
    user = User.objects.create_user(phone="09120000084")
    context = context_for(browser, live_server, 390, user)
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("account") + "#code=123456")
        page.get_by_label("ایمیل (اختیاری)").fill("new.buyer@gmail.com")
        page.get_by_role("button", name="فرستادن کد به ایمیل").click()
        cells = page.locator(".otp__cell")
        expect(cells.first).to_be_visible()
        page.wait_for_timeout(500)
        expect(cells.first).to_have_value("")
        expect(page.locator("#account-email").get_by_role("alert")).to_have_count(0)
        assert "code=" not in page.url
        # The narrowest phone shows all six boxes whole.
        page.set_viewport_size({"width": 320, "height": 700})
        card = page.locator("#account-email").bounding_box()
        assert min(cells.nth(n).bounding_box()["x"] for n in range(6)) > card["x"] + 8
    finally:
        context.close()
