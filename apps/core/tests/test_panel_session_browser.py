"""In a real browser, the panel's sign-in stays at the panel's address."""

import re

import pytest
from django.conf import settings
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.core.middleware import PANEL_COOKIE

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

PASSWORD = "CorrectHorse!2026"  # noqa: S105 — a fixture value, not a credential
STAFF = "09121110001"


def test_signing_in_to_the_panel_signs_nobody_in_on_the_shop(browser, live_server):
    User.objects.create_superuser("operator@example.test", PASSWORD, phone=STAFF)
    context = browser.new_context()
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("admin:login"))
        page.locator("input[name=username]").fill(STAFF)
        page.locator("input[name=password]").fill(PASSWORD)
        page.locator("input[name=password]").press("Enter")
        expect(page).to_have_url(live_server.url + reverse("admin:index"))

        cookies = {cookie["name"]: cookie for cookie in context.cookies()}
        assert cookies[PANEL_COOKIE]["path"] == reverse("admin:index")
        assert cookies[PANEL_COOKIE]["httpOnly"]
        assert settings.SESSION_COOKIE_NAME not in cookies

        page.goto(live_server.url + reverse("account"))
        expect(page).to_have_url(re.compile(re.escape(live_server.url + reverse("login"))))
    finally:
        context.close()
