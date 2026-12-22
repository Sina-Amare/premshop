import re
from decimal import Decimal

import pytest
from playwright.sync_api import expect

from apps.cart.models import CartItem
from apps.cart.tests.test_toast_plan_total import LOGO
from apps.catalog.models import Plan, Product
from apps.catalog.tests.test_admin_browser import open_panel as open_panel

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


SETTLED = """() => {
    const toast = document.querySelector('#cart-toast').getBoundingClientRect();
    return toast.top >= document.querySelector('.v-header').getBoundingClientRect().bottom + 8;
}"""


@pytest.mark.parametrize("width", [390, 1440])
def test_untimed_cart_keeps_unavailable_selections_until_explicit_removal(
    browser, live_server, plan, width, tmp_path
):
    plan.stock_quantity = 2
    plan.save()
    # A logo narrows the toast's text column, as every seeded product's does.
    plan.product.image = "products/sample.svg"
    plan.product.save()
    context = browser.new_context(viewport={"width": width, "height": 1000})
    other_context = browser.new_context(viewport={"width": width, "height": 1000})
    for each in (context, other_context):
        each.route(
            f"**{plan.product.image.url}",
            lambda route: route.fulfill(content_type="image/svg+xml", body=LOGO),
        )
    page, other = context.new_page(), other_context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(live_server.url + plan.product.get_absolute_url())
        page.locator("#qty").fill("2")
        expect(page.get_by_role("button", name="بیشتر", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="بیشتر", exact=True)).to_be_disabled()
        expect(page.locator("#qty-limit")).to_contain_text("از این محصول تا ۲ عدد می‌توانید بخرید.")
        # The toast follows the header's height, which settles when the web font arrives; a
        # measurement taken in that frame caught the header grown and the toast not yet moved.
        page.evaluate("document.fonts.ready")
        page.locator(".buybox__cta").click()
        expect(page.locator("#cart-toast")).to_be_visible()
        expect(page.locator("#cart-toast .cart-toast__art")).to_be_visible()
        # The header can still settle a frame after the toast shows, and the toast follows it:
        # the toast's settled place is checked, not the frame it appeared in.
        page.wait_for_function(SETTLED)
        toast = page.locator("#cart-toast").bounding_box()
        header = page.locator(".v-header").bounding_box()
        purchase = page.locator(".buybox__cart").bounding_box()
        cart = page.locator(".v-cart").bounding_box()
        # Phones: the width of the screen; wider: hung under the cart icon it reports on.
        anchor = width / 2 if width < 720 else cart["x"] + cart["width"] / 2
        assert abs(toast["x"] + toast["width"] / 2 - anchor) <= 1
        assert toast["y"] >= header["y"] + header["height"] + 8
        assert toast["height"] <= 140 and toast["width"] <= 400
        assert toast["y"] + toast["height"] <= purchase["y"]
        expect(page).to_have_url(live_server.url + plan.product.get_absolute_url())
        expect(page.locator(".v-cart__count")).to_have_text("۲")
        expect(page.locator(".buybox__cart")).to_be_visible()
        assert page.locator("#cart-toast").count() == 1
        page.evaluate("document.fonts.ready")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(tmp_path / f"toast-{width}.png"), full_page=True)
        other.goto(live_server.url + plan.product.get_absolute_url())
        expect(other.locator(".buybox__cta")).to_be_enabled()
        page.locator("#cart-toast a").click()
        expect(page.locator("[data-reservation-clock]")).to_have_count(0)
        expect(page.locator('.cart-stepper [value="1"]')).to_be_visible()
        expect(page.locator('.cart-stepper [value="1"]')).to_be_disabled()
        page.screenshot(path=str(tmp_path / f"selected-{width}.png"), full_page=True)
        page.locator('.cart-stepper [value="-1"]').click()
        expect(page.locator(".cart-quantity input[name=quantity]")).to_have_value("1")
        plan.stock_quantity = 0
        plan.save()
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator(".cart-line__stock")).to_have_text("ناموجود")
        # The shop changed the cart, not the buyer: no success word over a stock-out.
        expect(page.locator("#cart-announcement")).to_have_text("سبد خرید به‌روز شد.")
        expect(page.locator(".cart-line__warning [data-notice-body]")).to_have_text(
            "برای ادامه‌ی خرید، لطفاً این مورد را از سبد خرید خود حذف کنید."
        )
        expect(page.locator(".cart-line__restock")).to_be_visible()
        assert CartItem.objects.get().quantity == 1
        expect(page.locator(".cart-line__amount")).to_have_count(0)
        expect(page.locator(".cart-summary__total")).not_to_contain_text("رایگان")
        page.screenshot(path=str(tmp_path / f"unavailable-{width}.png"), full_page=True)
        page.locator(".cart-remove").click()
        expect(page.locator(".cart-empty")).to_be_visible()
        # The buyer's own removal still opens with the success word.
        expect(page.locator("#cart-announcement")).to_have_text(
            re.compile(r"^موفق .+ از سبد خرید حذف شد\.$")
        )
        plan.stock_quantity = 2
        plan.save()
        other.reload()
        expect(other.locator("#qty")).to_have_attribute("max", "2")
        assert not errors
    finally:
        context.close()
        other_context.close()


@pytest.mark.parametrize("unavailable_line", [False, True])
@pytest.mark.parametrize("width", [320, 390])
def test_toast_total_wraps_beside_the_cart_link_instead_of_running_under_it(
    browser, live_server, plan, width, unavailable_line
):
    plan.sale_price = Decimal("1180000")
    plan.save()
    other = Product.objects.create(
        category=plan.product.category,
        name="سرویس دوم",
        slug="second",
        status=Product.Status.ACTIVE,
    )
    second = Plan.objects.create(
        product=other,
        title="سه ماهه",
        cost_price=1,
        sale_price=Decimal("1390000"),
        max_quantity=3,
        input_type=Plan.InputType.NONE,
        telegram_required=False,
    )
    context = browser.new_context(viewport={"width": width, "height": 900})
    page = context.new_page()
    try:
        page.goto(live_server.url + other.get_absolute_url())
        page.locator(".buybox__cta").click()
        expect(page.locator("#cart-toast")).to_be_visible()
        if unavailable_line:
            # The total's label grows to «محصولات آماده‌ی خرید» when a line cannot be bought.
            Plan.objects.filter(pk=second.pk).update(is_available=False)
        page.goto(live_server.url + plan.product.get_absolute_url())
        page.evaluate("document.fonts.ready")
        page.locator(".buybox__cta").click()
        total = page.locator("#cart-toast [data-toast-total]")
        expect(total).to_be_visible()
        if unavailable_line:
            expect(total).to_contain_text("آماده‌ی خرید")
        # The toast slides in, so measure once it has stopped.
        page.wait_for_timeout(900)
        fits, text_box, link_box = page.evaluate("""() => {
              const total = document.querySelector('#cart-toast [data-toast-total]');
              const link = document.querySelector('#cart-toast > a');
              const range = document.createRange();
              range.selectNodeContents(total);
              const text = range.getBoundingClientRect();
              const l = link.getBoundingClientRect();
              return [total.scrollWidth <= total.clientWidth,
                      [text.left, text.right, text.top, text.bottom],
                      [l.left, l.right, l.top, l.bottom]];
            }""")
        assert fits, "the total's text is wider than its own cell"
        apart = text_box[1] <= link_box[0] + 1 or link_box[1] <= text_box[0] + 1
        assert apart or text_box[3] <= link_box[2] or link_box[3] <= text_box[2]
    finally:
        context.close()


def test_rapid_clicks_submit_once_and_toasts_never_stack(browser, live_server, plan):
    page = browser.new_page(viewport={"width": 390, "height": 1000})
    try:
        page.goto(live_server.url + plan.product.get_absolute_url())
        page.locator(".buybox__cta").evaluate("button => { for(let i=0;i<30;i++) button.click(); }")
        expect(page.locator("#cart-toast")).to_be_visible()
        assert CartItem.objects.get().quantity == 1
        expect(page).to_have_url(live_server.url + plan.product.get_absolute_url())
        page.locator(".buybox__cta").click()
        expect(page.locator(".v-cart__count")).to_have_text("۲")
        assert page.locator(".cart-toast:visible").count() == 1
        page.locator("[data-toast-close]").click()
        expect(page.locator("#cart-toast")).to_be_hidden()
        expect(page.locator(".v-cart")).to_be_focused()
    finally:
        page.close()


@pytest.mark.parametrize("initial_stock", [0, 1])
def test_increased_stock_updates_quantity_and_price_on_an_open_product_page(
    browser, live_server, plan, initial_stock
):
    plan.stock_quantity = initial_stock
    plan.save()
    page = browser.new_page()
    try:
        page.goto(live_server.url + plan.product.get_absolute_url())
        expect(page.locator("#qty-row")).to_be_hidden()
        plan.stock_quantity = 2
        plan.save()
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator("#qty-row")).to_be_visible()
        expect(page.locator("#qty")).to_have_attribute("max", "2")
        expect(page.locator(".buybox__cta")).to_be_enabled()
        expect(page.locator("[data-plan-price] .price__num").first).to_be_visible()
    finally:
        page.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_admin_stock_section_and_live_counts(open_panel, plan, width, tmp_path):
    from apps.cart.services import add_to_cart
    from apps.cart.tests.test_services import request_for

    plan.stock_quantity = 3
    plan.save()
    add_to_cart(request_for(), plan_id=plan.pk, quantity=2)
    page = open_panel(f"/admin/catalog/product/{plan.product_id}/change/", width=width)
    stock = page.locator("#id_plans-0-stock_quantity")
    stock.scroll_into_view_if_needed()
    expect(stock).to_have_value("3")
    expect(page.get_by_text("۳ تا مانده", exact=True)).to_be_visible()
    # The plan's boxes sit under its own title and name themselves; no heading repeats them.
    expect(page.get_by_label("حداکثر تعداد در هر سفارش").first).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(tmp_path / f"admin-stock-{width}.png"), full_page=True)
