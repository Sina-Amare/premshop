"""In a real browser, the panel's sign-in stays at the panel's address."""

import re

import pytest
from django.conf import settings
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.catalog.models import Category
from apps.core import sms
from apps.core.middleware import PANEL_COOKIE

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

PASSWORD = "CorrectHorse!2026"  # noqa: S105 — a fixture value, not a credential
STAFF, CUSTOMER = "09121110001", "09121110002"


def panel_sign_in(page, live_server):
    from apps.accounts import totp

    user = User.objects.create_superuser("operator@example.test", PASSWORD, phone=STAFF)
    secret, _ = totp.provision_for_user(user)
    page.goto(live_server.url + reverse("admin:login"))
    page.locator("input[name=username]").fill(STAFF)
    page.locator("input[name=password]").fill(PASSWORD)
    page.locator("input[name=otp_code]").fill(totp.code_at(secret))
    page.locator("input[name=otp_code]").press("Enter")
    expect(page).to_have_url(live_server.url + reverse("admin:index"))


def test_signing_in_to_the_panel_signs_nobody_in_on_the_shop(browser, live_server):
    context = browser.new_context()
    page = context.new_page()
    try:
        panel_sign_in(page, live_server)

        cookies = {cookie["name"]: cookie for cookie in context.cookies()}
        assert cookies[PANEL_COOKIE]["path"] == reverse("admin:index")
        assert cookies[PANEL_COOKIE]["httpOnly"]
        assert settings.SESSION_COOKIE_NAME not in cookies

        page.goto(live_server.url + reverse("account"))
        expect(page).to_have_url(re.compile(re.escape(live_server.url + reverse("login"))))
    finally:
        context.close()


def test_a_panel_form_open_during_a_shop_sign_in_is_saved(browser, live_server):
    context = browser.new_context()
    panel, shop = context.new_page(), context.new_page()
    try:
        panel_sign_in(panel, live_server)
        panel.goto(live_server.url + reverse("admin:catalog_category_add"))
        panel.fill("[name=name]", "آموزش")
        panel.fill("[name=slug]", "learn")

        shop.goto(live_server.url + reverse("login-code"))
        shop.fill("main [name=phone]", CUSTOMER)
        shop.press("main [name=phone]", "Enter")
        shop.wait_for_url("**" + reverse("login-code-verify"))
        [code] = re.findall(r"\b\d{6}\b", sms.outbox[-1][1])
        shop.locator(".otp__cell").first.click()
        shop.keyboard.type(code)
        shop.wait_for_url("**" + reverse("account"))

        with panel.expect_navigation():
            panel.locator("[name=_save]").click()
        assert Category.objects.filter(slug="learn").exists()

        # The panel's other two forms that lead out of its pages.
        for action in (reverse("admin:set_language"), reverse("admin:logout")):
            with panel.expect_navigation() as moved:
                panel.locator(f'form[action="{action}"]').last.evaluate("f => f.requestSubmit()")
            assert moved.value.status == 200, action
        expect(panel).to_have_url(live_server.url + reverse("admin:login"))
        shop.reload()
        expect(shop).to_have_url(live_server.url + reverse("account"))
    finally:
        context.close()
