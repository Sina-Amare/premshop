import pytest
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.models import Delivery
from apps.orders.tests.test_delivery import VALUE, queued
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [390, 1440])
def test_operator_delivers_with_the_keyboard_alone(
    browser, live_server, buyer, plan, operator, width
):
    order, item = queued(buyer, plan, operator)
    client = Client()
    client.force_login(operator)
    context = browser.new_context(
        viewport={"width": width, "height": 1000}, java_script_enabled=False
    )
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    detail = reverse("admin:orders_order_change", args=[order.pk])
    deliver = reverse("admin:orders_order_deliver", args=[order.pk, item.pk])

    def fits():
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

    try:
        page.goto(live_server.url + detail)
        # The delivery stands open on the order's own page, whose old address leads to it too.
        expect(page.get_by_role("heading", name="اطلاعات تحویل", exact=True)).to_be_visible()
        page.goto(live_server.url + deliver)
        expect(page.get_by_role("heading", name="اطلاعات تحویل", exact=True)).to_be_visible()
        fits()
        page.get_by_label("عنوان ۱", exact=True).focus()
        page.keyboard.type("رمز عبور")
        page.keyboard.press("Tab")
        page.keyboard.type(VALUE)
        page.keyboard.press("Enter")
        card = page.locator("[data-delivery-card]")
        expect(card).to_contain_text(VALUE)
        fits()
        confirm = page.get_by_role("button", name="ثبت تحویل", exact=True)
        confirm.focus()
        page.keyboard.press("Enter")
        expect(page.get_by_role("button", name="نمایش اطلاعات تحویل", exact=True)).to_be_visible()
        assert page.url.endswith(detail)
        assert VALUE not in page.content()
        fits()
        page.get_by_role("button", name="نمایش اطلاعات تحویل", exact=True).focus()
        page.keyboard.press("Enter")
        expect(page.locator("[data-delivery-card]")).to_contain_text(VALUE)
        fits()
        # Signing out works from here too: under no-referrer the form posted Origin: null.
        with page.expect_navigation() as left:
            page.locator("#logout-form").evaluate("form => form.submit()")
        assert left.value.status == 200
        page.goto(live_server.url + detail)
        assert reverse("admin:login") in page.url
    finally:
        context.close()
    assert Delivery.objects.get().order_item_id == item.pk


def test_back_and_reload_after_a_refused_form_open_the_page_not_a_resend_question(
    browser, live_server, buyer, plan, operator
):
    """The page a POST answers with takes the address of its own page, so neither Back from the
    next page nor a reload asks to send the form again or lands on an address without a page."""
    _, item = queued(buyer, plan, operator)
    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    deliver = live_server.url + reverse("admin:orders_order_deliver", args=[item.order_id, item.pk])
    try:
        page.goto(deliver)
        page.get_by_text("محصول دیرتر از مهلت می‌رسد", exact=True).click()
        page.locator("#delay-note").fill("تأمین‌کننده جواب نداد")
        page.get_by_role("button", name="ثبت تأخیر در تحویل", exact=True).click()
        expect(page.locator("#delay-hours-error")).to_be_visible()
        expect(page.locator("#delay-hours")).to_be_focused()
        expect(page.locator("#delay-note")).to_have_value("تأمین‌کننده جواب نداد")
        assert page.url == deliver
        # What is typed would be lost, so leaving asks first.
        page.on("dialog", lambda dialog: dialog.accept())
        page.locator(".order-page__ways a").first.click()
        page.wait_for_url(f"**{reverse('admin:orders_order_changelist')}**")
        page.go_back()
        expect(page.get_by_role("heading", name="اطلاعات تحویل", exact=True)).to_be_visible()
        response = page.reload()
        assert response is not None and response.status == 200
        assert response.request.method == "GET"
    finally:
        context.close()


def test_a_mistake_and_the_preview_are_in_sight_and_typed_details_are_not_lost_unasked(
    browser, live_server, buyer, plan, operator
):
    """On a phone the form stands under the order's facts and the supply box: a refusal or a preview
    left the page at its top, where nothing seemed to have happened."""
    _, item = queued(buyer, plan, operator)
    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": 390, "height": 560})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    deliver = live_server.url + reverse("admin:orders_order_deliver", args=[item.order_id, item.pk])
    preview = page.get_by_role("button", name="پیش‌نمایش", exact=True)
    asks = """() => {
        const leaving = new Event('beforeunload', {cancelable: true});
        window.dispatchEvent(leaving);
        return leaving.defaultPrevented;
    }"""
    try:
        page.goto(deliver)
        assert not page.evaluate(asks)
        page.get_by_label("عنوان ۱", exact=True).fill("ایمیل")
        assert page.evaluate(asks)
        preview.click()
        value = page.get_by_label("مقدار ۱", exact=True)
        expect(value).to_be_focused()
        expect(value).to_be_in_viewport()
        # The box the reason is about is the red one, not a grey one like the rest.
        reason = page.locator("#id_value_0_error")
        red = reason.evaluate("box => getComputedStyle(box).color")
        expect(value).to_have_css("border-top-color", red)
        assert page.evaluate(asks)
        value.fill(VALUE)
        preview.click()
        expect(page.get_by_role("heading", name="پیش‌نمایش", exact=True)).to_be_focused()
        expect(page.locator("[data-delivery-card]")).to_be_in_viewport()
        assert page.evaluate(asks)
        page.get_by_role("button", name="ویرایش", exact=True).click()
        expect(page.get_by_label("مقدار ۱", exact=True)).to_have_value(VALUE)
        assert page.evaluate(asks)
        page.get_by_role("button", name="پیش‌نمایش", exact=True).click()
        page.get_by_role("button", name="ثبت تحویل", exact=True).click()
        page.wait_for_url(f"**{reverse('admin:orders_order_change', args=[item.order_id])}**")
        expect(page.get_by_text("تحویل ثبت شد")).to_be_visible()
        # The page that held the form was replaced, so Back never opens a form that is used.
        page.goto(deliver)
        page.wait_for_url(f"**{reverse('admin:orders_order_change', args=[item.order_id])}**")
        expect(page.get_by_text("این محصول تحویل داده شده است.")).to_be_visible()
        expect(preview).to_have_count(0)
    finally:
        context.close()
    assert Delivery.objects.get().order_item_id == item.pk
