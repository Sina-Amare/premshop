"""Rails and the orbit move on their own, hold for a visitor, and never under reduced motion."""

import pytest
from playwright.sync_api import expect

from apps.catalog.models import Category, Plan, Product

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.fixture
def catalog():
    for group in range(2):
        category = Category.objects.create(
            name=f"دسته {group}", slug=f"group-{group}", sort_order=group
        )
        for i in range(8):
            product = Product.objects.create(
                category=category,
                name=f"Service {group}-{i}",
                slug=f"service-{group}-{i}",
                status="active",
            )
            Plan.objects.create(
                product=product,
                title="۱ ماهه",
                cost_price=1,
                sale_price=200000,
                promo_price=150000 if group == 0 else None,
            )


def test_a_rail_moves_on_its_own_and_holds_while_pointed_at_or_moved(browser, live_server, catalog):
    page = browser.new_page(viewport={"width": 1440, "height": 2000})
    try:
        page.goto(live_server.url + "/")
        expect(page.locator("[data-hero-toggle],[data-rail-toggle]")).to_have_count(0)
        # The offers and each department: every row on the page moves.
        expect(page.locator("[data-rail][data-rail-auto]")).to_have_count(3)
        rail = page.locator("[data-rail]").first
        track = rail.locator("[data-rail-track]")
        page.mouse.move(0, 0)
        track.evaluate(
            "e => new Promise((done, fail) => { const at = e.scrollLeft;"
            " setTimeout(() => fail(new Error('the rail never moved')), 15000);"
            " setInterval(() => { if (Math.abs(e.scrollLeft - at) > 50) done(); }, 100); })"
        )
        rail.locator(".v-section__head").hover()
        page.wait_for_timeout(800)
        held = track.evaluate("e=>e.scrollLeft")
        page.wait_for_timeout(6000)
        assert track.evaluate("e=>e.scrollLeft") == held, "pointed at, a rail holds"
        rail.locator("[data-rail-prev]").click()
        page.mouse.move(0, 0)
        page.wait_for_timeout(800)
        moved = track.evaluate("e=>e.scrollLeft")
        page.wait_for_timeout(6000)
        assert track.evaluate("e=>e.scrollLeft") == moved, "moved by a visitor, it waits longer"
    finally:
        page.close()


def test_manual_browsing_resumes_motion_without_a_settings_menu(browser, live_server, catalog):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    try:
        page.goto(live_server.url + "/")
        expect(page.locator("[data-motion-settings],[data-motion-preference]")).to_have_count(0)
        page.mouse.move(0, 0)
        item = page.locator(".po-node").first
        page.wait_for_timeout(250)
        moving = item.get_attribute("style")
        page.wait_for_timeout(350)
        assert item.get_attribute("style") != moving
        item.locator("a").focus()
        page.evaluate("document.activeElement.blur()")
        page.wait_for_timeout(250)
        expect(page.locator("html")).to_have_attribute("data-motion", "on")
        stopped = item.get_attribute("style")
        page.wait_for_timeout(350)
        assert item.get_attribute("style") != stopped
        page.reload()
        expect(page.locator("html")).to_have_attribute("data-motion", "on")
        rail = page.locator("[data-rail]").first
        rail.locator("[data-rail-next]").click()
        page.evaluate("document.activeElement.blur()")
        page.mouse.move(0, 0)
        track = rail.locator("[data-rail-track]")
        page.wait_for_timeout(400)
        before = track.evaluate("e=>e.scrollLeft")
        page.wait_for_timeout(1000)
        assert track.evaluate("e=>e.scrollLeft") == before
        expect(page.locator("html")).to_have_attribute("data-motion", "on")
        page.reload()
        page.emulate_media(reduced_motion="reduce")
        expect(page.locator("html")).to_have_attribute("data-motion", "off")
    finally:
        page.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_reduced_motion_shelves_do_not_advance(browser, live_server, catalog, width):
    page = browser.new_page(viewport={"width": width, "height": 1000}, reduced_motion="reduce")
    try:
        page.goto(live_server.url + "/")
        rail = page.locator("[data-rail]").first
        rail.scroll_into_view_if_needed()
        page.mouse.move(0, 0)
        page.wait_for_timeout(6300)
        assert rail.locator("[data-rail-track]").evaluate("e=>e.scrollLeft") == 0
        rail.locator("[data-rail-next]").click()
        page.wait_for_function(
            '() => Math.abs(document.querySelector("[data-rail-track]").scrollLeft)>50'
        )
    finally:
        page.close()


def test_open_plan_dialog_holds_all_motion(browser, live_server, catalog):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    try:
        page.goto(live_server.url + "/")
        page.locator("[data-rail]").first.locator("[data-quick-open]").first.click()
        expect(page.locator("#quick-plans")).to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-motion", "off")
        track = page.locator("[data-rail-track]").first
        before = track.evaluate("e=>e.scrollLeft")
        page.wait_for_timeout(6300)
        assert track.evaluate("e=>e.scrollLeft") == before
        page.keyboard.press("Escape")
        expect(page.locator("html")).to_have_attribute("data-motion", "on")
    finally:
        page.close()
