"""A quantity is typed, not spun: Persian digits are taken, and a wrong count is settled or refused in Persian."""

import pytest
from playwright.sync_api import expect

from apps.core.formatting import to_persian_digits

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def test_the_product_quantity_takes_persian_digits_and_settles_into_range(
    browser, live_server, plan
):
    context = browser.new_context(viewport={"width": 390, "height": 900})
    page = context.new_page()
    try:
        page.goto(live_server.url + plan.product.get_absolute_url())
        field = page.locator("#qty")
        limit = int(field.get_attribute("max"))
        assert limit >= 2
        assert field.get_attribute("type") == "text"
        assert page.locator("#buy-form").evaluate("form => form.noValidate")

        field.fill("۲")
        expect(field).to_have_value("2")

        field.fill("99")
        field.press("Tab")
        expect(field).to_have_value(str(limit))
        expect(page.locator("#qty-limit")).to_have_text("از این محصول تا ۳ عدد می‌توانید بخرید.")

        field.fill("")
        field.press("Tab")
        expect(field).to_have_value("1")

        # Enter submits at once, without a blur: the count is settled on the way out.
        field.fill("۹۹")
        field.press("Enter")
        expect(page.locator("#cart-toast")).to_be_visible()
        expect(page.locator(".v-cart__count")).to_have_text(to_persian_digits(limit))
        assert page.locator(".cart-add-error").is_hidden()
    finally:
        context.close()


def test_the_cart_quantity_takes_persian_digits_and_a_wrong_count_is_refused_in_persian(
    browser, live_server, plan
):
    context = browser.new_context(viewport={"width": 390, "height": 900})
    page = context.new_page()
    try:
        page.goto(live_server.url + plan.product.get_absolute_url())
        page.locator(".buybox__cta").click()
        expect(page.locator("#cart-toast")).to_be_visible()
        page.goto(live_server.url + "/cart/")
        field = page.locator(f"#quantity-{plan.pk}")
        assert field.get_attribute("type") == "text"
        assert page.locator(".cart-quantity").evaluate("form => form.noValidate")

        field.fill("۲")
        expect(field).to_have_value("2")
        expect(page.locator(f'[data-cart-plan="{plan.pk}"] [name=step][value="1"]')).to_be_enabled()

        field.fill("999")
        expect(
            page.locator(f'[data-cart-plan="{plan.pk}"] [name=step][value="1"]')
        ).to_be_disabled()
        field.press("Enter")
        error = page.locator(f'[data-cart-plan="{plan.pk}"] .cart-line__error')
        expect(error).to_be_visible()
        expect(error).to_contain_text("از این محصول تا ")
        expect(field).to_have_value("999")
    finally:
        context.close()
