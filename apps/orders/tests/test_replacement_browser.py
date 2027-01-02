import pytest
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.models import Delivery, OrderItem
from apps.orders.tests.test_delivery import queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_replacement import (
    ANSWER,
    CLAIM,
    DELAY,
    NEW_VALUE,
    REJECTION,
    delivered,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def keyboard_page(browser, live_server, operator, width):
    client = Client()
    client.force_login(operator)
    context = browser.new_context(
        viewport={"width": width, "height": 1000}, java_script_enabled=False
    )
    context.add_cookies(browser_cookies(client, live_server.url))
    return context, context.new_page()


@pytest.mark.parametrize("width", [390, 1440])
def test_operator_replaces_then_rejects_a_claim_with_the_keyboard_alone(
    browser, live_server, buyer, plan, operator, width
):
    order, item = delivered(buyer, plan, operator)
    context, page = keyboard_page(browser, live_server, operator, width)
    detail = live_server.url + reverse("admin:orders_order_change", args=[order.pk])
    problem = page.locator("summary", has_text="ثبت مشکل مشتری یا اصلاح اطلاعات تحویل")

    def fits():
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

    def open_claim(note):
        page.goto(detail)
        problem.focus()
        page.keyboard.press("Enter")
        expect(page.get_by_label("دلیل درخواست تعویض", exact=True)).to_be_visible()
        fits()
        page.get_by_label("دلیل درخواست تعویض", exact=True).focus()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Tab")
        expect(page.get_by_label("یادداشت", exact=True)).to_be_focused()
        page.keyboard.type(note)
        page.keyboard.press("Tab")
        page.keyboard.press("Enter")
        # The same page, with the request as its open work and the form of a new account chosen.
        expect(page.get_by_role("heading", name="پاسخ به درخواست")).to_be_visible()
        expect(page.get_by_text(note).first).to_be_visible()
        expect(page.get_by_role("radio", name="محصول جدید")).to_be_checked()
        fits()

    try:
        open_claim(CLAIM)
        page.get_by_label("عنوان ۱", exact=True).focus()
        page.keyboard.type("رمز عبور")
        page.keyboard.press("Tab")
        page.keyboard.type(NEW_VALUE)
        page.keyboard.press("Enter")
        expect(page.locator("[data-delivery-card]")).to_contain_text(NEW_VALUE)
        fits()
        page.get_by_role("button", name="ثبت تعویض", exact=True).focus()
        page.keyboard.press("Enter")
        expect(problem).to_be_visible()
        assert NEW_VALUE not in page.content()

        open_claim("دوباره مسدود شد")
        # The three answers are one set: an arrow goes from one to the next and shows its form.
        page.get_by_role("radio", name="محصول جدید").focus()
        page.keyboard.press("ArrowDown")
        expect(page.get_by_role("radio", name="رد درخواست")).to_be_checked()
        expect(page.get_by_label("عنوان ۱", exact=True)).to_be_hidden()
        page.get_by_label("پاسخ به مشتری", exact=True).focus()
        page.keyboard.type(ANSWER)
        page.keyboard.press("Tab")
        page.keyboard.type(REJECTION)
        page.keyboard.press("Tab")
        page.keyboard.press("Enter")
        expect(problem).to_be_visible()
        expect(page.get_by_text(ANSWER).first).to_be_visible()
        expect(page.get_by_text(REJECTION).first).to_be_visible()
        fits()
    finally:
        context.close()
    item.refresh_from_db()
    assert item.status == "DELIVERED" and Delivery.objects.filter(order_item=item).count() == 2


@pytest.mark.parametrize("width", [390, 1440])
def test_operator_records_a_supply_delay_with_the_keyboard_alone(
    browser, live_server, buyer, plan, operator, width
):
    order, item = queued(buyer, plan, operator)
    due = item.due_at
    context, page = keyboard_page(browser, live_server, operator, width)
    try:
        page.goto(live_server.url + reverse("admin:orders_order_deliver", args=[order.pk, item.pk]))
        page.locator("summary", has_text="محصول دیرتر از مهلت می‌رسد").focus()
        page.keyboard.press("Enter")
        times = page.get_by_label("مهلت جدید تحویل", exact=True)
        times.focus()
        for _ in range(3):
            page.keyboard.press("ArrowDown")
        chosen = times.evaluate("box => box.selectedOptions[0].textContent")
        page.keyboard.press("Tab")
        page.keyboard.type(DELAY)
        page.keyboard.press("Tab")
        page.keyboard.press("Enter")
        expect(page.locator("#delay-hours")).to_have_value("")
        expect(page.get_by_text("تأخیر ثبت شد. مهلت جدید تحویل:")).to_contain_text(chosen[-5:])
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    finally:
        context.close()
    item.refresh_from_db()
    assert item.due_at > due and OrderItem.objects.get(pk=item.pk).status == "QUEUED"
