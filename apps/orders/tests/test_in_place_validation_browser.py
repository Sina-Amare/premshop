"""The order page's in-place forms leave checking to the server, so a mistake is answered in Persian.

With the browser's own validation on, a missing star, a missing reason or a malformed email
stopped the form with an English tooltip before in-place.js saw the submit.
"""

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from apps.orders.tests.test_customer_browser import context_for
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
            section.get_by_role("button", name="ثبت نظر").click()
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
        claim.get_by_text("درخواست تعویض", exact=True).click()
        expect(claim.locator("form")).to_have_attribute("novalidate", "")
        with page.expect_response(lambda r: r.request.method == "POST") as sent:
            claim.get_by_role("button", name="ثبت درخواست تعویض").click()
        assert sent.value.status == 400
        expect(claim.get_by_role("alert")).to_contain_text("یکی از دلیل‌ها را انتخاب کنید.")
        expect(page).to_have_url(url)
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
