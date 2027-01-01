"""The sign-in page's own frame: the shop that follows the customer, and nothing that leads away."""

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from apps.catalog.models import Category, Product

pytestmark = pytest.mark.django_db(transaction=True)


def test_the_shelves_hold_services_on_sale_each_brand_once(client):
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    for slug in ("chatgpt-go", "chatgpt-plus", "gemini-pro", "grok-plus"):
        Product.objects.create(
            name=slug,
            slug=slug,
            category=category,
            image=f"products/{slug}.webp",
            status=Product.Status.DRAFT if slug == "grok-plus" else Product.Status.ACTIVE,
        )
    page = client.get(reverse("login-code")).content.decode()
    assert page.count("<image ") == 2
    assert "products/chatgpt-go.webp" in page and "products/gemini-pro.webp" in page


def test_the_frame_keeps_the_way_back_and_support_only(client):
    page = client.get(reverse("login-code")).content.decode()
    assert 'class="v-search"' not in page and "v-footer" not in page
    assert "بازگشت به فروشگاه" in page and "پشتیبانی" in page and 'href="#main"' in page


@pytest.mark.browser
@pytest.mark.parametrize("width", [320, 390, 1440])
def test_the_shop_follows_the_number_and_the_code(browser, live_server, width):
    context = browser.new_context(viewport={"width": width, "height": 844})
    page = context.new_page()
    page.goto(live_server.url + reverse("login-code"))
    number = page.locator("main input[name=phone]")
    button = page.get_by_role("button", name="دریافت کد ورود")
    assert button.bounding_box()["y"] + button.bounding_box()["height"] < 560
    number.fill("0912")
    expect(page.locator(".shop-bulb.is-lit")).to_have_count(4)
    expect(page.locator(".shop-parcel")).to_be_hidden()
    page.evaluate("document.querySelector('.shop-scene').stayed = true")
    number.fill("09121230009")
    button.click()
    page.wait_for_url("**/login/code/verify/")
    # Moving on to the code does not start the picture over; the parcel is on the counter.
    assert page.evaluate("document.querySelector('.shop-scene').stayed")
    expect(page.locator(".shop-parcel")).to_be_visible()
    expect(page.locator(".shop-bell")).to_be_hidden()
    page.locator(".otp__cell").first.press_sequentially("12")
    expect(page.locator(".shop-dot.is-lit")).to_have_count(2)
    assert page.evaluate("document.documentElement.scrollWidth") == width
    context.close()
