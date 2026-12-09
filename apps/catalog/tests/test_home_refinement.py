import pytest
from playwright.sync_api import expect

from apps.catalog.models import Category, Plan, Product
from apps.core.tests.test_accessibility_browser import STYLED

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.fixture
def products():
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    for index in range(8):
        product = Product.objects.create(
            category=category,
            name="ChatGPT Plus چت جی‌پی‌تی پلاس" if index == 0 else f"Service {index}",
            slug=f"service-{index}",
            status="active",
        )
        Plan.objects.create(product=product, title="یک‌ماهه", cost_price=1, sale_price=1234567)


@pytest.mark.parametrize("width", [320, 390, 760])
def test_a_phone_department_is_one_row_that_scrolls_inside_its_panel(
    browser, live_server, products, width
):
    """Every product is in the row, two whole cards and the edge of a third in view; the
    row scrolls inside its panel and never widens the page."""
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        page.evaluate("() => document.fonts.ready")
        section = page.locator(".v-category-section").first
        cards = section.locator(".pcard")
        expect(cards).to_have_count(8)
        boxes = [card.bounding_box() for card in cards.all()]
        assert all(abs(box["y"] - boxes[0]["y"]) < 1 for box in boxes)
        assert all(0 <= box["x"] and box["x"] + box["width"] <= width for box in boxes[:2])
        track = section.locator("[data-rail-track]")
        assert track.evaluate("el => el.scrollWidth > el.clientWidth")
        expect(section.locator(".v-dept-more")).to_have_count(1)
        assert not page.evaluate("document.documentElement.scrollWidth > innerWidth")
    finally:
        page.close()
