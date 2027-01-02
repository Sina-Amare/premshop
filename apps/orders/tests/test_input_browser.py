import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.core.middleware import PANEL_CSRF_COOKIE
from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.tests.test_input_clock import event_id, purchase
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("language", ["fa", "en"])
def test_operator_input_cycle_and_customer_handoff(
    browser, live_server, buyer, plan, operator, width, language, tmp_path
):
    order, item = purchase(buyer, plan, operator, at=timezone.now())
    client = Client()
    client.force_login(operator)
    context = browser.new_context(
        viewport={"width": width, "height": 1000}, java_script_enabled=False
    )
    context.add_cookies(
        [
            *browser_cookies(client, live_server.url),
            {"name": settings.LANGUAGE_COOKIE_NAME, "value": language, "url": live_server.url},
        ]
    )
    page = context.new_page()
    detail = reverse("admin:orders_order_change", args=[order.pk])
    receipt = "ثبت دریافت اطلاعات" if language == "fa" else "Record the details as received"
    request = "درخواست اطلاعات از مشتری" if language == "fa" else "Ask the customer for details"
    missing = (
        "اطلاعات فعال‌سازی کم یا اشتباه است"
        if language == "fa"
        else "The activation details are missing or wrong"
    )
    work = "#order-now-title"

    def shot(name, path, landmark):
        assert page.url.endswith(path)
        found = (
            page.locator(landmark)
            if landmark.startswith("#")
            else page.get_by_text(landmark, exact=True)
        )
        expect(found.filter(visible=True).first).to_be_visible()
        page.evaluate("document.fonts.ready")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=str(tmp_path / f"{name}-{language}-{width}.png"), full_page=True)

    def open_more():
        # Asking the customer stops the clock, so it waits closed under the delivery.
        page.locator("summary", has_text=missing).focus()
        page.keyboard.press("Enter")
        expect(page.get_by_role("button", name=request, exact=True)).to_be_visible()

    def ask():
        page.locator("#request-question").fill("این جیمیل پیدا نشد.")
        page.get_by_role("button", name=request, exact=True).click()

    try:
        page.goto(live_server.url + detail)
        shot("first-wait", detail, work)
        episode = event_id(item)
        page.get_by_role("button", name=receipt, exact=True).focus()
        page.keyboard.press("Enter")
        open_more()
        here = f"{detail}?item={item.pk}"
        shot("received", here, work)
        ask()
        expect(page.get_by_role("button", name=receipt, exact=True)).to_be_visible()
        shot("paused", here, work)
        stale = reverse("admin:orders_order_input_action", args=[order.pk, item.pk, "receive"])
        response = page.request.post(
            live_server.url + stale,
            form={
                "expected_event_id": str(episode),
                "csrfmiddlewaretoken": next(
                    c["value"] for c in context.cookies() if c["name"] == PANEL_CSRF_COOKIE
                ),
            },
        )
        assert response.status == 400
        # Render the actual error response at its action URL.
        page.goto(live_server.url + detail)
        page.locator('input[name="expected_event_id"]').first.evaluate(
            "(el, data) => { el.value = data.id; el.form.setAttribute('action', data.url); }",
            {"id": str(episode), "url": stale},
        )
        page.get_by_role("button", name=receipt, exact=True).click()
        error = (
            "وضعیت محصول عوض شده است. صفحه را دوباره باز کنید."
            if language == "fa"
            else "The item's status has changed. Open the page again to see where it stands."
        )
        shot("stale", stale, error)
        page.goto(live_server.url + detail)
        page.get_by_role("button", name=receipt, exact=True).click()
        open_more()
        item.refresh_from_db()
        assert item.status == "QUEUED" and item.sla_paused_at is None

        # A new waiting episode exercises the customer's handoff prompt.
        ask()
        expect(page.get_by_role("button", name=receipt, exact=True)).to_be_visible()
        client.force_login(buyer)
        context.add_cookies(browser_cookies(client, live_server.url))
        customer = reverse("order-detail", args=[order.order_number])
        page.goto(live_server.url + customer)
        prompt = "اطلاعات فعال‌سازی، شماره‌ی سفارش و شناسه‌ی پشتیبانی را در تلگرام برای پشتیبانی بفرستید."
        shot("customer", customer, prompt)
        assert page.locator("html").get_attribute("dir") == "rtl"
        assert "expected_event_id" not in page.content()
        assert "Details received" not in page.content()
        # Sending the details is the action, so the card holds what to send and where.
        expect(
            page.locator("#order-next").get_by_role("link", name="پیام به پشتیبانی در تلگرام")
        ).to_have_attribute("href", "https://t.me/premshop_support")
        expect(page.locator("#order-next #support-identifier")).to_be_visible()
        expect(page.locator("#order-next")).to_contain_text(
            "هیچ‌وقت رمز کارت یا رمز پویا را از شما نمی‌خواهد."
        )
    finally:
        context.close()
