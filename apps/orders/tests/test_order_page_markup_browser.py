"""What the order page's markup does once a browser lays it out."""

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from apps.orders import models
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.test_customer_browser import context_for
from apps.orders.tests.test_customer_claim import delivered
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import paid_order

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
        page.locator('.order-nav a[href="#order-purchase"]').click()
        page.locator("#order-conditions > summary").click()
        parts = page.locator("#order-conditions .order-terms__name").evaluate(
            "e => Array.from(e.children).map(child => child.tagName)"
        )
        assert parts == ["SPAN"]
    finally:
        page.context.close()


def test_the_public_tracking_page_keeps_its_badge_beside_the_name_and_its_brand_plain(
    browser, live_server, buyer, plan
):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    page = browser.new_page(viewport={"width": 390, "height": 900})
    try:
        page.goto(live_server.url + reverse("order-tracking", args=[order.tracking_token]))
        name = page.locator("section.order-public h2").bounding_box()
        badge = page.locator("section.order-public .badge").bounding_box()
        assert name is not None and badge is not None
        assert badge["y"] < name["y"] + name["height"], "the badge dropped to a row of its own"
        brand = page.locator(".order-brand a")
        assert brand.evaluate("e => getComputedStyle(e).borderBottomWidth") == "0px"
    finally:
        page.close()


def test_an_order_row_tile_is_48px_and_going_back_leads_with_its_chevron(
    browser, live_server, buyer, plan, operator, monkeypatch
):
    monkeypatch.setattr("apps.orders.views.ORDERS_PER_PAGE", 1)
    for _ in range(2):
        paid_order(buyer, operator, [OrderLine(plan, 1)])
    page = context_for(browser, live_server, buyer, 390).new_page()
    try:
        page.goto(live_server.url + reverse("order-list") + "?tab=current&page=2")
        tile = page.locator(".order-link .order-art").first.bounding_box()
        assert tile is not None and tile["width"] == tile["height"] >= 44
        back = page.get_by_role("link", name="صفحه‌ی قبل")
        # The chevron leads the words and points back, which in a right-to-left page is right.
        parts = back.evaluate("e => [...e.childNodes].map(n => n.nodeName.toLowerCase())")
        assert parts == ["svg", "#text"]
        assert (
            back.locator("svg")
            .evaluate("e => getComputedStyle(e).transform")
            .startswith("matrix(-1")
        )
    finally:
        page.context.close()
