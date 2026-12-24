from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.core.tests.test_panel_session import browser_cookies
from apps.core.tests.test_status_tones import assert_panel_notice
from apps.orders.tests.test_queue_admin import make_order

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [390, 1440])
def test_a_holiday_from_start_to_end_by_keyboard(
    browser, live_server, buyer, plan, width, tmp_path
):
    owner = User.objects.create_superuser("holiday-browser@example.test")
    client = Client()
    client.force_login(owner)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    holiday_page = live_server.url + reverse("admin:orders_order_holiday")
    order = make_order(buyer, plan, due_at=timezone.now() + timedelta(hours=3))
    item = order.items.get()

    def check(url, landmark):
        page.wait_for_url(lambda current: current.startswith(url))
        expect(page.get_by_text(landmark, exact=False).first).to_be_visible()
        page.evaluate("document.fonts.ready")
        assert page.locator("html").get_attribute("dir") == "rtl"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

    def press(name):
        button = page.get_by_role("button", name=name, exact=True)
        button.focus()
        page.keyboard.press("Enter")

    try:
        page.goto(holiday_page)
        check(holiday_page, "وضعیت فروشگاه")
        expect(page.locator("#holiday-title + .panel-pill")).to_have_text("باز")
        expect(page.locator("[data-holiday-banner]")).to_have_count(0)
        press("شروع تعطیلی")
        check(holiday_page, "تا پایان تعطیلی سفارش جدید نمی‌گیریم.")
        page.screenshot(path=tmp_path / f"holiday-confirm-{width}.png")
        press("تأیید و شروع تعطیلی")
        check(holiday_page, "مدت تعطیلی تا الان")
        expect(page.get_by_text("ثبت سفارش بسته است", exact=True)).to_be_visible()
        page.screenshot(path=tmp_path / f"holiday-open-{width}.png")
        # The page itself says it with its figures; every other page carries the banner.
        banner = page.locator("[data-holiday-banner]")
        expect(banner).to_have_count(0)
        queue = live_server.url + reverse("admin:orders_order_changelist")
        page.goto(queue)
        check(queue, "در تعطیلی، ")
        assert_panel_notice(banner, "info", icon="pause_circle")
        page.emulate_media(color_scheme="dark")
        page.reload()
        expect(page.locator("html.dark")).to_have_count(1)
        assert_panel_notice(banner, "info", icon="pause_circle")
        deliver = live_server.url + reverse("admin:orders_order_deliver", args=[order.pk, item.pk])
        page.goto(deliver)
        check(deliver, "در تعطیلی فروشگاه، مهلت تحویل متوقف است")
        expect(page.get_by_role("button", name="پیش‌نمایش")).to_be_visible()
        page.get_by_role("link", name="مدیریت تعطیلی").focus()
        page.keyboard.press("Enter")
        check(holiday_page, "نزدیک‌ترین مهلت بعد از تعطیلی")
        press("پایان تعطیلی")
        press("تأیید و پایان تعطیلی")
        # The heading of the past holidays is on every step, so it does not say the page has changed.
        check(holiday_page, "تعطیلات تمام شد و برگشتیم.")
        expect(page.get_by_role("heading", name="تعطیلی‌های گذشته")).to_be_visible()
        page.screenshot(path=tmp_path / f"holiday-reopened-{width}.png")
        expect(page.locator(".holiday-past li")).to_have_count(1)
        expect(page.locator("[data-holiday-banner]")).to_have_count(0)
        assert not errors
    finally:
        context.close()
