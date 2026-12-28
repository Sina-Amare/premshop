"""On a phone the cart band keeps its art, the goods dropping into the basket (owner, 2026-12-01).

Hiding the art at phone widths left the back arrow floating in the middle of the band. The way
back to the products sits under the last item, at every width, and the art takes the band's end.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from apps.core.tests.test_accessibility_browser import context_for
from apps.core.tests.test_phone_layout_browser import WIDTHS, shop  # noqa: F401

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

BOXES = """() => {
  const box = s => document.querySelector(s).getBoundingClientRect();
  const band = box('.cart-hero'), art = box('.cart-art'), title = box('.cart-hero h1');
  const apart = (a, b) => a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top;
  return {
    art: Math.round(art.width),
    inside: art.left >= band.left && art.right <= band.right,
    clear: apart(art, title),
    reachesEnd: art.left - band.left < 24,
  };
}"""


def test_the_cart_band_keeps_its_art_on_a_phone(browser, live_server, shop):  # noqa: F811
    for width in WIDTHS:
        context = context_for(browser, live_server, width, None)
        page = context.new_page()
        try:
            page.goto(live_server.url + "/p/chatgpt-plus/")
            page.locator(".buybox label:has(input[type=radio])").first.click()
            page.locator(".buybox button[type=submit]:visible").first.click()
            expect(page.locator(".v-cart__count")).to_be_visible()
            page.goto(live_server.url + "/cart/")
            expect(page.locator(".cart-hero .cart-art")).to_be_visible()
            expect(page.locator(".cart-back")).to_have_count(1)
            expect(page.locator(".cart-lines .cart-back")).to_be_visible()
            found = page.evaluate(BOXES)
            assert found["art"] >= 100, (width, found)
            assert found["inside"] and found["clear"] and found["reachesEnd"], (width, found)
        finally:
            context.close()


def test_on_a_desktop_the_back_link_sits_under_the_items(browser, live_server, shop):  # noqa: F811
    context = context_for(browser, live_server, 1440, None)
    page = context.new_page()
    try:
        page.goto(live_server.url + "/p/chatgpt-plus/")
        page.locator(".buybox label:has(input[type=radio])").first.click()
        page.locator(".buybox button[type=submit]:visible").first.click()
        expect(page.locator(".v-cart__count")).to_be_visible()
        page.goto(live_server.url + "/cart/")
        expect(page.locator(".cart-back")).to_have_count(1)
        expect(page.locator(".cart-lines .cart-back")).to_have_text("بازگشت به سرویس‌ها")
        expect(page.locator(".cart-hero .cart-art")).to_be_visible()
    finally:
        context.close()
