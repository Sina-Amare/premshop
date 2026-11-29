import pytest
from playwright.sync_api import expect

from apps.catalog.management.commands.seed_catalog import CATEGORIES
from apps.catalog.models import Category, Product

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [320, 390, 1001, 1150, 1151, 1440])
def test_category_themes_fit_the_existing_storefront(browser, live_server, width):
    for order, (slug, name, icon, tone, art) in enumerate(CATEGORIES):
        category = Category.objects.create(
            slug=slug, name=name, icon=icon, tone=tone, art=art, sort_order=order
        )
        Product.objects.create(
            slug=f"product-{slug}", name=f"Service {order}", status="active", category=category
        )
    music = Category.objects.get(slug="music")
    video = Product.objects.get(slug="product-media")
    video.additional_categories.add(music)
    with browser.new_page(
        viewport={"width": width, "height": 900}, reduced_motion="reduce"
    ) as page:
        page.goto(live_server.url)
        expect(page.locator(".v-dept-banner[data-dept-tone]")).to_have_count(7)
        assert page.evaluate("document.documentElement.scrollWidth") == width
        nav = page.locator(".v-desktop-cats") if width > 1150 else page.locator(".v-mobile-cats")
        if width <= 1150:
            nav.locator("summary").click()
        expect(nav.get_by_role("link", name=music.name)).to_be_visible()
        assert nav.evaluate("node => node.getBoundingClientRect().right") <= width

        page.goto(f"{live_server.url}/c/music/")
        expect(page.locator("h1")).to_have_text(music.name)
        expect(page.locator('.dept-art[data-dept-art="headphones"]')).to_have_count(1)
        assert (
            page.locator(".v-dept-hero").evaluate(
                "node => getComputedStyle(node).getPropertyValue('--dept').trim()"
            )
            == "#4d3271"
        )
        assert (
            page.locator(".dept-art__bar").first.evaluate(
                "node => getComputedStyle(node).animationName"
            )
            == "none"
        )
        assert page.evaluate("document.documentElement.scrollWidth") == width
        page.locator(f'main a[href="{video.get_absolute_url()}"]').first.click()
        expect(page.locator("h1")).to_have_text(video.name)
        expect(page.locator(".crumbs a").last).to_have_attribute("href", "/c/media/")
        assert (
            page.locator(".pdp__head").evaluate(
                "node => getComputedStyle(node).getPropertyValue('--dept').trim()"
            )
            == "#851d3d"
        )
        assert page.evaluate("document.documentElement.scrollWidth") == width
