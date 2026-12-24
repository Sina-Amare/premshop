from datetime import UTC, datetime
from io import BytesIO

import pytest
from django.urls import reverse
from PIL import Image
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.core.email_log import fingerprint
from apps.core.formatting import format_jalali
from apps.core.models import MailAttempt
from apps.core.tests.test_status_tones import assert_panel_notice
from apps.orders.tests.test_customer_browser import context_for

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def icon_ink(pill) -> float:
    """Share of the pill's 14px icon box, at its inline start, drawn off its own tint.

    The triangle is a CSS mask, so a broken mask leaves the box empty while the
    computed style still names it."""
    edge, width = pill.evaluate(
        "el => {const css = getComputedStyle(el);"
        " return [parseFloat(css.borderRightWidth) + parseFloat(css.paddingRight),"
        " el.getBoundingClientRect().width];}"
    )
    image = Image.open(BytesIO(pill.screenshot())).convert("RGB")
    scale = image.width / width
    start, side = image.width - round(edge * scale), round(14 * scale)
    x, y = start + round(2 * scale), image.height // 2
    tint = image.crop((x, y, x + 1, y + 1)).tobytes()
    # Only the centred square: the pill's own border lines would count as ink.
    top = (image.height - side) // 2
    pixels = image.crop((start - side, top, start, top + side)).tobytes()
    drawn = [
        sum(abs(a - b) for a, b in zip(pixels[i : i + 3], tint, strict=True)) > 90
        for i in range(0, len(pixels), 3)
    ]
    return sum(drawn) / len(drawn)


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("state", ["empty", "warning", "reserve", "exhausted", "unavailable"])
def test_mail_panel_states_and_private_address_search(
    browser, live_server, settings, width, state, tmp_path
):
    settings.EMAIL_QUOTA_RESET_DATE = datetime.now(UTC).date().replace(day=1).isoformat()
    settings.EMAIL_QUOTA_STARTING_USAGE = {
        "empty": 0,
        "warning": 800,
        "reserve": 900,
        "exhausted": 1000,
        "unavailable": 0,
    }[state]
    if state == "unavailable":
        settings.EMAIL_QUOTA_RESET_DATE = ""
    if state != "empty":
        for status in MailAttempt.Status:
            MailAttempt.objects.create(
                template="password_reset",
                recipient_hash=fingerprint("buyer@example.test"),
                status=status,
                error_type="SMTPServerDisconnected" if status == "uncertain" else "",
            )
    operator = User.objects.create_superuser("mail-owner@example.test")
    context = context_for(browser, live_server, operator, width)
    page = context.new_page()
    path = reverse("admin:core_mailattempt_changelist")
    try:
        page.goto(live_server.url + path)
        expect(page).to_have_url(live_server.url + path)
        expect(page.locator("#searchbar")).to_be_visible()
        if state == "empty":
            expect(page.locator("[data-mail-quota]")).to_have_count(0)
        else:
            quota = page.locator("[data-mail-quota]")
            tone = "error" if state in ("exhausted", "unavailable") else "warning"
            assert_panel_notice(quota, tone)
            # In the row: the filter above the list offers the same words.
            row = page.locator("#result_list tbody").first
            expect(row.get_by_text("کد بازیابی رمز عبور", exact=True)).to_be_visible()
            expect(page.locator(".field-requested_at").first).to_contain_text(
                format_jalali(datetime.now(UTC))
            )
            # The column of the table is as wide as its longest result; a card on a phone gives each
            # result the width it needs, on one line and with nothing cut.
            if width == 1440:
                assert page.locator("td.field-status_pill").first.evaluate(
                    "el => el.clientWidth >= 140"
                )
            for one in page.locator("td.field-status_pill .panel-pill").all():
                assert one.evaluate(
                    "el => el.scrollWidth <= el.clientWidth + 1 && el.clientHeight < 36"
                ), one.inner_text()
            pill = page.locator('.panel-pill[data-tone="problem"]:visible').first
            assert pill.evaluate("el => getComputedStyle(el, '::before').maskImage").endswith(
                '#panel-problem-icon")'
            )
            expect(page.locator("#panel-problem-icon use")).to_have_attribute("href", "#i-alert")
            assert icon_ink(pill) > 0.05
        assert page.locator("html").get_attribute("dir") == "rtl"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.evaluate("document.fonts.ready")
        page.screenshot(path=str(tmp_path / f"mail-{state}-{width}.png"), full_page=True)
        if state != "empty":
            page.emulate_media(color_scheme="dark")
            page.reload()
            expect(page.locator("html.dark")).to_have_count(1)
            assert_panel_notice(quota, tone)
        page.locator("#searchbar").fill("buyer@example.test")
        page.locator("#changelist-search button").click()
        expect(page).to_have_url(live_server.url + path + "?q=" + fingerprint("buyer@example.test"))
        assert "buyer@example.test" not in page.content()
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_the_address_search_is_a_labelled_44px_form_that_reports_a_bad_address(
    browser, live_server, width
):
    operator = User.objects.create_superuser("mail-owner@example.test")
    context = context_for(browser, live_server, operator, width)
    page = context.new_page()
    path = reverse("admin:core_mailattempt_changelist")
    try:
        page.goto(live_server.url + path)
        label = page.locator("label[for=searchbar]").bounding_box()
        field = page.locator("#searchbar").bounding_box()
        assert field["height"] >= 44
        assert page.locator("#changelist-search button").bounding_box()["height"] >= 44
        # The label has air above the box instead of sitting on its border.
        assert field["y"] - (label["y"] + label["height"]) >= 4
        # A malformed address reaches the server, which says so in the panel's own words,
        # instead of the browser's English tooltip stopping the form.
        page.locator("#searchbar").fill("not-an-email")
        page.locator("#changelist-search button").click()
        expect(page.get_by_text("نشانی ایمیل را کامل وارد کنید.")).to_be_visible()
        page.locator("#searchbar").fill("buyer@example.test")
        page.locator("#changelist-search button").click()
        reset = page.get_by_role("link", name="پاک کردن جستجو", exact=True)
        expect(reset).to_be_visible()
        expect(reset).to_have_css("text-decoration-line", "underline")
        assert reset.bounding_box()["height"] >= 44
    finally:
        context.close()
