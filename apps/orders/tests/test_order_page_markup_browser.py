"""What the order page's markup does once a browser lays it out."""

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from apps.orders import models
from apps.orders.tests.test_customer_browser import context_for
from apps.orders.tests.test_customer_claim import delivered
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def open_order(browser, live_server, buyer, order, width=390):
    page = context_for(browser, live_server, buyer, width).new_page()
    page.goto(live_server.url + reverse("order-detail", args=[order.order_number]))
    return page


def test_the_recovery_notice_keeps_its_support_link_inside_the_sentence(
    browser, live_server, buyer, plan, operator
):
    order, _ = delivered(buyer, plan, operator)
    models.Order.objects.filter(pk=order.pk).update(placement_email="")
    page = open_order(browser, live_server, buyer, order)
    try:
        link = page.locator("[data-delivery-recovery] a")
        expect(link).to_be_visible()
        box = link.bounding_box()
        # Three stacked lines of two letters each was the crushed link: «پش / تیبا / نی».
        assert box is not None and box["width"] > 40 and box["height"] < 40
    finally:
        page.context.close()


def test_a_product_and_plan_heading_is_one_flex_item_so_its_comma_stays_with_its_text(
    browser, live_server, buyer, plan, operator
):
    order, item = delivered(buyer, plan, operator)
    page = open_order(browser, live_server, buyer, order)
    try:
        page.locator("#order-conditions > summary").click()
        for heading in (f"#order-review-{item.pk}", "#order-conditions .order-terms__name"):
            parts = page.locator(heading).evaluate(
                "e => Array.from(e.children).map(child => child.tagName)"
            )
            assert parts == ["SPAN"], heading
    finally:
        page.context.close()
