"""The order page's in-place forms leave checking to the server, so a mistake is answered in Persian.

With the browser's own validation on, a missing star, a missing reason or a malformed email
stopped the form with an English tooltip before in-place.js saw the submit.
"""

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from apps.orders.tests.test_customer_browser import context_for, open_section
from apps.orders.tests.test_customer_claim import delivered
from apps.orders.tests.test_customer_input import waiting
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def order_page(browser, live_server, buyer, order):
    page = context_for(browser, live_server, buyer, 390).new_page()
    url = live_server.url + reverse("order-detail", args=[order.order_number])
    page.goto(url)
    return page, url


def test_a_review_without_a_star_is_refused_in_persian_in_place(
    browser, live_server, buyer, plan, operator
):
    order, _ = delivered(buyer, plan, operator)
    page, url = order_page(browser, live_server, buyer, order)
    try:
        section = page.locator("#order-reviews")
        expect(section.locator("form")).to_have_attribute("novalidate", "")
        with page.expect_response(lambda r: r.request.method == "POST") as sent:
            # The button comes with the first star; a browser without that rule sends it bare.
            section.locator("form").evaluate("form => form.requestSubmit()")
        assert sent.value.status == 400
        expect(section.get_by_role("alert")).to_contain_text(
            "امتیاز خریدتان را از ۱ تا ۵ انتخاب کنید."
        )
        expect(page).to_have_url(url)
    finally:
        page.context.close()


def test_a_claim_without_a_reason_is_refused_in_persian_in_place(
    browser, live_server, buyer, plan, operator
):
    order, item = delivered(buyer, plan, operator)
    page, url = order_page(browser, live_server, buyer, order)
    try:
        claim = page.locator(f'[data-claim-item="{item.pk}"]')
        open_section(page, "requests")
        expect(claim.locator("form")).to_have_attribute("novalidate", "")
        with page.expect_response(lambda r: r.request.method == "POST") as sent:
            claim.get_by_role("button", name="ثبت درخواست تعویض").click()
        assert sent.value.status == 400
        expect(claim.get_by_role("alert")).to_contain_text("یکی از دلیل‌ها را انتخاب کنید.")
        expect(page).to_have_url(url + "#order-requests")
    finally:
        page.context.close()


def test_a_malformed_activation_email_is_refused_in_persian_in_place(
    browser, live_server, buyer, plan, operator
):
    order, item = waiting(buyer, plan, operator)
    page, url = order_page(browser, live_server, buyer, order)
    try:
        box = page.locator(f'[data-input-item="{item.pk}"]')
        expect(box.locator("form")).to_have_attribute("novalidate", "")
        box.locator('[name="customer_input"]').fill("a@b")
        with page.expect_response(lambda r: r.request.method == "POST") as sent:
            box.get_by_role("button", name="ثبت اطلاعات").click()
        assert sent.value.status == 400
        expect(page.get_by_role("alert")).to_be_visible()
        expect(page).to_have_url(url)
    finally:
        page.context.close()


def test_a_form_whose_request_is_lost_keeps_what_was_typed_and_says_so(
    browser, live_server, buyer, plan, operator
):
    order, item = delivered(buyer, plan, operator)
    page, url = order_page(browser, live_server, buyer, order)
    try:
        claim = page.locator(f'[data-claim-item="{item.pk}"]')
        open_section(page, "requests")
        claim.get_by_role("radio").first.check()
        claim.locator('[name="detail"]').fill("از دیروز وارد نمی‌شود.")
        send = claim.get_by_role("button", name="ثبت درخواست تعویض")
        # The first request never arrives; the second arrives and its answer is lost.
        page.route("**/claim/", lambda route: route.abort())
        # A person presses a button they already see; the tool's own glide to it would go on after.
        send.evaluate("button => button.scrollIntoView({block: 'center', behavior: 'instant'})")
        send.click()
        expect(claim.get_by_role("alert")).to_contain_text("پاسخی از سایت نرسید")
        expect(claim.get_by_role("alert")).to_be_in_viewport()
        expect(claim.locator('[name="detail"]')).to_have_value("از دیروز وارد نمی‌شود.")
        item.refresh_from_db()
        assert item.status == "DELIVERED"
        page.unroute("**/claim/")

        def answer_lost(route):
            route.fetch()
            route.abort()

        page.route("**/claim/", answer_lost)
        send.click()
        expect(claim.locator("form[data-sending]")).to_have_count(0)
        expect(claim.get_by_role("alert")).to_have_count(1)
        page.unroute("**/claim/")
        # Pressing again is what the notice asks for: the page shows the request, filed once.
        send.click()
        expect(claim.locator('[data-state="claim_open"]')).to_be_visible()
        assert item.events.filter(to_status="REPLACEMENT_REQUESTED").count() == 1
        expect(page).to_have_url(url + "#order-requests")
    finally:
        page.context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_what_became_of_a_request_is_said_clear_of_the_fixed_header(
    browser, live_server, buyer, plan, operator, width
):
    order, item = delivered(buyer, plan, operator)
    page, _ = order_page(browser, live_server, buyer, order)
    try:
        page.set_viewport_size({"width": width, "height": 900})
        open_section(page, "requests")
        claim = page.locator(f'[data-claim-item="{item.pk}"]')
        claim.get_by_role("radio").first.check()
        send = claim.get_by_role("button", name="ثبت درخواست تعویض")
        send.evaluate("button => button.scrollIntoView({block: 'end', behavior: 'instant'})")
        send.click()
        said = page.get_by_text("درخواست تعویض ثبت شد.")
        expect(said).to_be_visible()
        # Longer than a glide to it takes.
        page.wait_for_timeout(900)
        header = page.locator(".v-header").bounding_box()
        assert said.bounding_box()["y"] >= header["y"] + header["height"]
        expect(claim.locator('[data-state="claim_open"]')).to_be_in_viewport()
    finally:
        page.context.close()


def test_a_button_that_says_it_is_working_can_be_pressed_again_when_no_answer_came(
    browser, live_server, buyer, settings
):
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-15"
    page = context_for(browser, live_server, buyer, 390).new_page()
    page.goto(live_server.url + reverse("account"))
    try:
        page.get_by_text("ویرایش ایمیل").click()
        email = page.locator("main input[name=email]:visible")
        email.fill("after@gmail.com")
        page.route("**/account/", lambda route: route.abort())
        page.get_by_role("button", name="فرستادن کد به ایمیل").click()
        expect(page.get_by_role("alert")).to_contain_text("پاسخی از سایت نرسید")
        expect(email).to_have_value("after@gmail.com")
        page.unroute("**/account/")
        page.get_by_role("button", name="فرستادن کد به ایمیل").click()
        expect(page.locator("main").get_by_role("status")).to_contain_text("کد را به ایمیل")
    finally:
        page.context.close()
