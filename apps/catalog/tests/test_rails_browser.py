"""Offers move only when the visitor asks."""

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.catalog.models import Category, Plan, Product

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def test_offers_hold_while_a_key_is_in_them_and_advance_manually(browser, live_server):
    category = Category.objects.create(name="محصولات", slug="services")
    for i in range(8):
        product = Product.objects.create(
            category=category, name=f"Service {i}", slug=f"service-{i}", status="active"
        )
        Plan.objects.create(
            product=product,
            title="۱ ماهه",
            cost_price=100,
            sale_price=200,
            promo_price=150,
            promo_ends_at=timezone.now() + timedelta(days=2),
        )
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    try:
        page.clock.install()
        page.goto(live_server.url + "/")
        rail = page.locator("[data-rail]").first
        rail.scroll_into_view_if_needed()
        rail.locator("[data-rail-next]").focus()
        assert rail.locator("[data-rail-next]").evaluate("e => e.matches(':focus-visible')")
        page.mouse.move(0, 0)
        track = rail.locator("[data-rail-track]")
        before = track.evaluate("e=>e.scrollLeft")
        page.clock.fast_forward(13000)
        # A smooth scroll would start after the timers ran; give one the time to show.
        page.wait_for_timeout(600)
        assert track.evaluate("e=>e.scrollLeft") == before
        rail.locator("[data-rail-next]").click()
        page.wait_for_function(
            'Math.abs(document.querySelector("[data-rail-track]").scrollLeft) > 50'
        )
        assert (
            rail.locator(".v-section-mark").evaluate("e=>getComputedStyle(e).animationName")
            == "none"
        )
    finally:
        page.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_the_next_arrow_moves_a_department_row_a_card_at_a_time(browser, live_server, width):
    # A phone's row is inset from its panel's edges; an arrow that measured cards from
    # the track's border moved by the inset alone, and the snap pulled the row back.
    category = Category.objects.create(name="محصولات", slug="services")
    for i in range(8):
        product = Product.objects.create(
            category=category, name=f"Service {i}", slug=f"service-{i}", status="active"
        )
        Plan.objects.create(product=product, title="۱ ماهه", cost_price=100, sale_price=200)
    page = browser.new_page(viewport={"width": width, "height": 900}, reduced_motion="reduce")
    try:
        page.goto(live_server.url + "/")
        rail = page.locator(".v-dept [data-rail]")
        rail.scroll_into_view_if_needed()
        track = rail.locator("[data-rail-track]")
        step = track.evaluate(
            "e=>{const [a,b]=e.querySelectorAll('.pcard');"
            "return a.getBoundingClientRect().right-b.getBoundingClientRect().right}"
        )
        for presses in (1, 2):
            rail.locator("[data-rail-next]").click()
            page.wait_for_timeout(400)
            assert abs(track.evaluate("e=>e.scrollLeft")) == pytest.approx(presses * step, abs=4)
    finally:
        page.close()
