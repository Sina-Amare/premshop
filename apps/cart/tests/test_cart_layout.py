from decimal import Decimal

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from apps.cart.models import Cart, CartItem
from apps.cart.services import cart_summary
from apps.cart.tests.test_cart_discount import _open_cart
from apps.catalog.models import Plan, Product
from apps.catalog.promises import PROMISES
from apps.core.support import details

pytestmark = pytest.mark.django_db


def test_subtotal_counts_the_same_purchasable_lines_as_total(plan, buyer):
    cart = Cart.objects.create(user=buyer)
    plan.promo_price = Decimal(150000)
    plan.save()
    CartItem.objects.create(cart=cart, plan=plan, quantity=2)
    for title, fields, quantity in [
        ("Regular", {}, 1),
        ("Unavailable", {"is_available": False}, 1),
        ("Invalid", {"max_quantity": 1}, 2),
    ]:
        option = Plan.objects.create(
            input_type=Plan.InputType.NONE,
            telegram_required=False,
            product=plan.product,
            title=title,
            cost_price=1,
            sale_price=300000,
            **fields,
        )
        CartItem.objects.create(cart=cart, plan=option, quantity=quantity)
    summary = cart_summary(cart)
    assert summary.subtotal == 700000
    assert summary.saving == 100000
    assert summary.subtotal - summary.saving == summary.total == 600000


@pytest.mark.parametrize("discount", [True, False])
def test_summary_shows_its_arithmetic_and_confirmed_help(client, plan, discount):
    if discount:
        plan.promo_price = Decimal(150000)
        plan.save()
    client.post("/cart/add/", {"plan": plan.pk})
    body = client.get("/cart/").content.decode()
    if discount:
        assert (
            body.index("جمع محصولات")
            < body.index("cart-summary__saving")
            < body.index("cart-summary__total")
        )
        assert "۲۰۰,۰۰۰" in body and "۵۰,۰۰۰" in body and "۱۵۰,۰۰۰" in body
    else:
        assert "جمع محصولات" not in body and "cart-summary__saving" not in body
    # The summary states the cart's own longest time, not the site-wide cap.
    assert plan.product.delivery_sentence in body and PROMISES[0].text not in body
    assert details()["hours"] in body and details()["telegram_url"] in body
    assert "افزودن محصول دیگر" not in body
    assert 'href="/checkout/">ادامه و ثبت سفارش</a>' in body
    assert "cart-line__amount-label" not in body and "cart-fixed-quantity" not in body
    client.post("/cart/quantity/", {"plan": plan.pk, "quantity": 2})
    assert "جمع ۲ عدد" in client.get("/cart/").content.decode()


def test_empty_cart_explains_sign_in_only_to_visitors(client, buyer):
    body = client.get("/cart/").content.decode()
    assert body.index("برای شروع، یک محصول را انتخاب کنید.") < body.index("دیدن محصولات")
    # The paragraph's own link, not the header's, which goes to the same page.
    signin = body[body.index('class="cart-empty__signin"') :]
    assert signin.split("</p>")[0].count(f'href="{reverse("login-code")}?next=/cart/"') == 1
    client.force_login(buyer)
    assert "cart-empty__signin" not in client.get("/cart/").content.decode()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [390, 1440])
def test_cart_controls_and_total_fit_the_new_layout(browser, live_server, plan, width):
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(live_server.url + plan.product.get_absolute_url())
        page.locator(".buybox__cta").click()
        expect(page.locator("#cart-toast")).to_be_visible()
        page.goto(live_server.url + "/cart/")
        expect(page.locator("h1")).to_contain_text("سبد خرید")
        expect(page.locator(".cart-back")).to_have_text("بازگشت به محصولات")
        assert page.locator(".cart-back").get_attribute("href") == "/#products"
        assert (
            page.locator(".cart-summary__total .price__num").evaluate(
                "e => getComputedStyle(e).fontVariantNumeric"
            )
            == "proportional-nums"
        )
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        for control in page.locator(".cart-remove,.cart-stepper button").all():
            box = control.bounding_box()
            assert box["width"] >= 44 and box["height"] >= 44
            assert control.get_attribute("aria-label")
        if width == 390:
            step = page.locator(".cart-stepper").bounding_box()
            remove = page.locator(".cart-remove").bounding_box()
            assert abs(step["y"] - remove["y"]) < 4
        page.locator(".cart-remove").click()
        expect(page.locator(".cart-empty")).to_be_visible()
        assert page.locator(".cart-empty .btn").get_attribute("href") == "/#products"
    finally:
        page.close()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [390, 1440])
def test_four_lines_keep_long_amounts_and_unavailable_items_readable(
    browser, live_server, client, plan, width, tmp_path
):
    selected = [plan]
    for number in range(3):
        product = Product.objects.create(
            category=plan.product.category,
            name=f"سرویس نمونه {number}",
            slug=f"cart-example-{number}",
            status=Product.Status.ACTIVE,
        )
        selected.append(
            Plan.objects.create(
                input_type=Plan.InputType.NONE,
                telegram_required=False,
                product=product,
                title="سه ماهه",
                cost_price=1,
                sale_price=999999999990 if number == 2 else 300000,
                max_quantity=3,
            )
        )
    for option in selected:
        client.post("/cart/add/", {"plan": option.pk, "quantity": 2})
    selected[2].is_available = False
    selected[2].save()
    page = _open_cart(browser, live_server, client, width)
    try:
        assert page.url == live_server.url + "/cart/"
        expect(page.locator("h1")).to_contain_text("سبد خرید")
        expect(page.locator(".cart-line")).to_have_count(4)
        expect(page.locator(".cart-line--unavailable")).to_have_count(1)
        expect(page.locator(".cart-line__restock")).to_have_text(
            "از پشتیبانی بپرسید چه زمانی دوباره موجود می‌شود."
        )
        if width == 390:
            long_line = page.locator(".cart-line").last
            controls = long_line.locator(".cart-line__controls").bounding_box()
            amount = long_line.locator(".cart-line__amount").bounding_box()
            assert amount["y"] >= controls["y"] + controls["height"]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        for amount in page.locator(".cart-money").all():
            assert amount.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
            box = amount.bounding_box()
            assert box["x"] >= 0 and box["x"] + box["width"] <= width + 1
        page.screenshot(
            path=str(tmp_path / f"cart-four-unavailable-long-{width}.png"), full_page=True
        )
    finally:
        page.close()
