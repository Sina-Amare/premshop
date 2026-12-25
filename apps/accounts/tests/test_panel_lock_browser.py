"""Real-browser verification of the panel's two-factor sign-in at 390 and 1440, fa and en."""

from __future__ import annotations

import pytest
from django.conf import settings
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts import totp
from apps.accounts.models import PanelSignInEvent, User

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

PASSWORD = "CorrectHorse!2026"  # noqa: S105 — test fixture value
STAFF_PHONE = "09123450077"


@pytest.mark.parametrize("language", ["fa", "en"])
@pytest.mark.parametrize("width", [390, 1440])
def test_panel_login_with_wrong_code_and_backup_code_in_both_languages_and_widths(
    browser, live_server, language, width
):
    user = User.objects.create_superuser("browser@example.test", PASSWORD, phone=STAFF_PHONE)
    _, backup_codes = totp.provision_for_user(user)

    context = browser.new_context(viewport={"width": width, "height": 900})
    context.add_cookies(
        [{"name": settings.LANGUAGE_COOKIE_NAME, "value": language, "url": live_server.url + "/"}]
    )
    page = context.new_page()
    try:
        login_url = live_server.url + reverse("admin:login")
        page.goto(login_url)
        page.wait_for_load_state("networkidle")

        # No horizontal overflow at narrow or desktop width.
        overflow = page.evaluate(
            "document.documentElement.scrollWidth > document.documentElement.clientWidth"
        )
        assert not overflow, f"horizontal overflow at {language}/{width}"

        # Expected label and input attributes.
        otp_input = page.locator("input[name=otp_code]")
        expect(otp_input).to_be_visible()
        expect(otp_input).to_have_attribute("inputmode", "numeric")
        expect(otp_input).to_have_attribute("dir", "ltr")

        expected_label = "کد احراز هویت" if language == "fa" else "Authenticator code"
        assert expected_label in page.content()

        # Wrong code shows unified error in the active language and stays on login page.
        page.fill("input[name=username]", STAFF_PHONE)
        page.fill("input[name=password]", PASSWORD)
        page.fill("input[name=otp_code]", "000000")
        with page.expect_navigation():
            page.click("button[type=submit]")

        expected_error = (
            "شماره‌ی موبایل، رمز عبور یا کد احراز هویت درست نیست."
            if language == "fa"
            else "The mobile number, password, or authenticator code is not right."
        )
        assert expected_error in page.content()
        assert not page.evaluate(
            "document.documentElement.scrollWidth > document.documentElement.clientWidth"
        )

        # Backup code (entered with hyphens as printed on paper) signs in cleanly.
        page.fill("input[name=username]", STAFF_PHONE)
        page.fill("input[name=password]", PASSWORD)
        page.fill("input[name=otp_code]", backup_codes[0])
        with page.expect_navigation():
            page.click("button[type=submit]")

        expect(page).to_have_url(live_server.url + reverse("admin:index"))
        assert PanelSignInEvent.objects.filter(
            user=user, outcome=PanelSignInEvent.Outcome.SIGNED_IN, used_backup_code=True
        ).exists()
    finally:
        context.close()
