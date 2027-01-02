import re

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.cart.models import Cart, CartItem
from apps.catalog.models import Plan, Product
from apps.cms.models import Page
from apps.core import sms
from apps.core.tests.test_panel_session import browser_cookies
from apps.orders import holiday
from apps.orders.models import Order
from apps.orders.tests.test_customer_browser import context_for
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def guest_context(browser, live_server, buyer, plan, width, *, javascript=True):
    account = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=account, plan=plan)
    guest = Client()
    guest.post(reverse("cart-add"), {"plan": plan.pk})
    key = guest.cookies[settings.SESSION_COOKIE_NAME].value
    context = browser.new_context(
        viewport={"width": width, "height": 1000},
        java_script_enabled=javascript,
    )
    context.add_cookies(
        [{"name": settings.SESSION_COOKIE_NAME, "value": key, "url": live_server.url}]
    )
    return context, account, key


def screenshot(page, label, width, directory):
    assert page.url.endswith(reverse("checkout"))
    expect(page.get_by_role("heading", name="ثبت سفارش", exact=True)).to_be_visible()
    page.evaluate("document.fonts.ready")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.screenshot(path=str(directory / f"{label}-{width}.png"), full_page=True)


@pytest.mark.parametrize("width", [390, 1440])
def test_checkout_open_in_the_browser_shows_the_holiday_without_losing_the_cart(
    browser, live_server, buyer, plan, operator, width, tmp_path
):
    cart = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=cart, plan=plan)
    with context_for(browser, live_server, buyer, width) as context:
        page = context.new_page()
        url = live_server.url + reverse("checkout")
        page.goto(url)
        place = page.get_by_role("button", name="ثبت سفارش", exact=True)
        expect(place).to_be_visible()
        holiday.start(actor=operator, expected_latest=None)
        place.click()
        expect(page).to_have_url(url)
        notice = page.locator("[data-checkout-holiday]")
        expect(notice).to_have_attribute("role", "alert")
        expect(notice).to_be_focused()
        expect(notice).to_have_css("outline-style", "none")
        time_colour = page.evaluate("""() => {
            const badge = document.createElement('span');
            badge.className = 'badge--time';
            document.body.append(badge);
            const colour = getComputedStyle(badge).color;
            badge.remove();
            return colour;
        }""")
        expect(notice).to_have_css("color", time_colour)
        page.emulate_media(forced_colors="active")
        expect(notice).to_have_attribute("data-notice", "warning")
        expect(notice.locator(".notice__label")).to_have_text("هشدار")
        expect(notice.locator(".notice__label")).to_be_visible()
        expect(notice.locator("svg use")).to_have_attribute("href", "#i-attention")
        assert notice.locator("svg").bounding_box()["width"] > 0
        screenshot(page, "checkout-holiday-forced-colors", width, tmp_path)
        page.emulate_media(forced_colors="none")
        expect(place).to_have_count(0)
        expect(page.get_by_role("link", name="بازگشت به سبد خرید")).to_be_visible()
        screenshot(page, "checkout-holiday", width, tmp_path)
    assert cart.items.filter(plan=plan).exists()


@pytest.mark.parametrize("width", [390, 1440])
def test_checkout_requires_email_when_the_buyer_has_no_contact(
    browser, live_server, plan, width, tmp_path
):
    buyer = User.objects.create_user(phone="09123456789")
    cart = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=cart, plan=plan)
    client = Client()
    client.force_login(buyer)

    with browser.new_context(viewport={"width": width, "height": 1000}) as context:
        context.add_cookies(
            [
                {
                    "name": settings.SESSION_COOKIE_NAME,
                    "value": client.session.session_key,
                    "url": live_server.url,
                }
            ]
        )
        page = context.new_page()
        page.goto(live_server.url + reverse("checkout"))
        email = page.get_by_label("ایمیل", exact=True)
        expect(email).to_have_attribute("required", "")
        expect(email).to_have_value("")
        screenshot(page, "checkout-blank", width, tmp_path)

        page.get_by_role("button", name="ثبت سفارش", exact=True).click()
        error = page.locator("#id_email_error")
        expect(error).to_be_visible()
        expect(page.get_by_text(error.inner_text(), exact=True)).to_have_count(1)
        expect(email).to_have_attribute("aria-invalid", "true")
        expect(email).to_have_value("")
        screenshot(page, "checkout-error", width, tmp_path)


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("javascript", [True, False])
def test_checkout_terms_stay_in_summary_outside_phone_bar(
    browser, live_server, buyer, plan, width, javascript, tmp_path
):
    Page.objects.filter(slug="terms").delete()
    terms = Page.objects.create(
        slug="terms",
        title="قوانین خرید",
        body="توضیحات هر محصول را پیش از خرید بخوانید.",
        description="شرایط خرید از PremShop",
        is_published=True,
    )
    cart = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=cart, plan=plan)
    for index in range(2):
        product = Product.objects.create(
            category=plan.product.category,
            name=f"سرویس نمونه {index + 2}",
            slug=f"sample-{index + 2}",
            status=Product.Status.ACTIVE,
        )
        extra = Plan.objects.create(
            product=product,
            title=plan.title,
            sale_price=plan.sale_price,
            cost_price=plan.cost_price,
            input_type=Plan.InputType.NONE,
            telegram_required=False,
        )
        CartItem.objects.create(cart=cart, plan=extra)
    client = Client()
    client.force_login(buyer)
    context = browser.new_context(
        viewport={"width": width, "height": 1000}, java_script_enabled=javascript
    )
    context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.session.session_key,
                "url": live_server.url,
            }
        ]
    )
    page = context.new_page()
    try:
        for state in ("published", "private", "missing"):
            if state == "private":
                terms.is_published = False
                terms.save()
            elif state == "missing":
                terms.delete()
            page.goto(live_server.url + reverse("checkout"))
            summary = page.get_by_role("complementary", name="خلاصه‌ی سفارش")
            link = summary.get_by_role("link", name="قوانین خرید", exact=True)
            if state == "published":
                expect(link).to_have_attribute("href", reverse("cms:terms"))
                link.scroll_into_view_if_needed()
                expect(link).to_be_in_viewport()
                assert link.bounding_box()["height"] >= 44
                words = link.get_by_text("قوانین خرید")
                assert words.evaluate("el => getComputedStyle(el).color") == (
                    summary.get_by_role("link", name="ویرایش سبد خرید").evaluate(
                        "el => getComputedStyle(el).color"
                    )
                )
                assert link.evaluate("el => el.closest('.cart-cta') === null")
                assert (
                    link.evaluate("el => getComputedStyle(el.parentElement).position") == "static"
                )
                if width == 390:
                    bar = summary.locator(".cart-cta--bar")
                    assert bar.evaluate("el => getComputedStyle(el).position") == "fixed"
                    assert link.bounding_box()["y"] + link.bounding_box()["height"] <= (
                        bar.bounding_box()["y"]
                    )
            else:
                expect(link).to_have_count(0)
            expect(page.get_by_role("checkbox")).to_have_count(0)
            screenshot(page, f"terms-{state}-js-{javascript}", width, tmp_path)
    finally:
        context.close()


def test_checkout_terms_open_without_losing_typed_details(browser, live_server, buyer, plan):
    """Checkout is no-store, so Back reloads it empty and typed details would be gone."""
    Page.objects.filter(slug="terms").delete()
    Page.objects.create(
        slug="terms",
        title="قوانین خرید",
        body="توضیحات هر محصول را پیش از خرید بخوانید.",
        description="شرایط خرید از PremShop",
        is_published=True,
    )
    Plan.objects.filter(pk=plan.pk).update(
        input_type=Plan.InputType.EMAIL,
        requires_customer_input=True,
        telegram_required=False,
        customer_input_label="ایمیل حساب",
        max_quantity=1,
    )
    cart = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=cart, plan=plan)
    client = Client()
    client.force_login(buyer)
    context = browser.new_context(viewport={"width": 390, "height": 1000})
    context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.session.session_key,
                "url": live_server.url,
            }
        ]
    )
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("checkout"))
        details = page.locator(f"#id_customer_input_{plan.pk}")
        details.fill("typed@example.test")
        expect(page.locator(f"#id_customer_input_{plan.pk}_helptext")).to_contain_text("وجود ندارد")
        summary = page.get_by_role("complementary", name="خلاصه‌ی سفارش")
        with context.expect_page(timeout=5000) as terms_tab:
            summary.get_by_role("link", name="قوانین خرید", exact=True).click()
        expect(terms_tab.value).to_have_url(live_server.url + reverse("cms:terms"))
        assert terms_tab.value.evaluate("window.opener") is None
        assert page.url.endswith(reverse("checkout"))
        assert details.input_value() == "typed@example.test"
    finally:
        context.close()


def test_a_checkout_answered_in_place_is_reloaded_and_returned_to_by_get(
    browser, live_server, buyer, plan
):
    """Applying a code with details typed answers the POST in place, so the history entry
    would be a POST: a reload resubmitted it and Back gave ERR_CACHE_MISS."""
    Plan.objects.filter(pk=plan.pk).update(
        input_type=Plan.InputType.EMAIL,
        requires_customer_input=True,
        telegram_required=False,
        customer_input_label="ایمیل حساب",
        max_quantity=1,
    )
    cart = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=cart, plan=plan)
    client = Client()
    client.force_login(buyer)
    context = browser.new_context(viewport={"width": 390, "height": 1000})
    context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.session.session_key,
                "url": live_server.url,
            }
        ]
    )
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("checkout"))
        page.locator(f"#id_customer_input_{plan.pk}").fill("typed@example.test")
        page.locator("#id_discount_code").fill("NOPE")
        # Waits for the answer's load, after its deferred checkout.js has run.
        with page.expect_navigation() as answered:
            page.get_by_role("button", name="اعمال کد تخفیف").click()
        assert answered.value.status == 400, "positive control: the POST was answered in place"
        with page.expect_request(lambda r: r.url.endswith(reverse("checkout"))) as again:
            page.reload()
        assert again.value.method == "GET"
        page.goto(live_server.url + reverse("home"))
        page.go_back()
        expect(page.get_by_role("heading", name="ثبت سفارش", exact=True)).to_be_visible()
        assert page.url.endswith(reverse("checkout"))
    finally:
        context.close()


@pytest.mark.parametrize("javascript", [True, False])
def test_inline_invalid_fields_use_persian_errors_in_english_browser(
    browser, live_server, javascript, monkeypatch
):
    monkeypatch.setattr("apps.accounts.otp.secrets.randbelow", lambda limit: 123456)
    context = browser.new_context(locale="en-US", java_script_enabled=javascript)
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("checkout"))
        page.get_by_label("شماره‌ی موبایل", exact=True).fill("12345")
        page.get_by_role("button", name="دریافت کد ورود", exact=True).click()
        if javascript:
            status = page.locator("[data-login-status]")
            expect(status).to_contain_text("۱۱ رقم باشد و با ۰۹")
            expect(status.locator("[data-notice]")).to_have_attribute("data-notice", "error")
            expect(status.locator(".notice__label")).to_have_text("خطا")
            expect(status.locator("svg use")).to_have_attribute("href", "#i-alert")
            page.get_by_label("شماره‌ی موبایل", exact=True).fill("09121230002")
            page.get_by_role("button", name="دریافت کد ورود", exact=True).click()
            expect(page.locator("[data-inline-code]")).to_be_visible()
            # Six cells, the plain field and its button hidden; the sixth digit sends the code.
            expect(page.locator(".otp__cell")).to_have_count(6)
            assert not page.get_by_role("button", name="تأیید کد و ادامه").is_visible()
            # The code's deadline counts down beside its label, and the buttons below
            # stand clear of the cells.
            expect(page.locator("[data-code-clock]")).to_contain_text("مانده")
            expect(page.locator("[data-inline-resend]")).to_have_css("margin-top", "12px")
            page.keyboard.type("000000")
            expect(page.locator("[data-login-status]")).to_contain_text("کد ورود اشتباه است")
        else:
            expect(page).to_have_url(live_server.url + reverse("login-code"))
            expect(page.locator(".field__error")).to_contain_text("۱۱ رقم باشد و با ۰۹")
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_inline_signin_merge_discount_stale_confirmation_and_purchase(
    browser,
    live_server,
    buyer,
    plan,
    width,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr("apps.accounts.otp.secrets.randbelow", lambda limit: 123456)
    User.objects.filter(pk=buyer.pk).update(phone="09121230003", email="buyer@gmail.com")
    context, cart, guest_key = guest_context(browser, live_server, buyer, plan, width)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(live_server.url + reverse("checkout"))
        screenshot(page, "guest", width, tmp_path)
        number = page.get_by_label("شماره‌ی موبایل", exact=True)
        number.press("Enter")
        expect(number).to_have_attribute("aria-invalid", "true")
        expect(number).to_have_accessible_description(re.compile("شماره"))
        number.fill("09121230003")
        page.get_by_role("button", name="دریافت کد ورود", exact=True).click()
        # The step shows while the code is on its way; it can be typed once it was sent.
        expect(page.locator("[data-inline-code] .otp__cell").first).to_be_focused()
        expect(number).not_to_have_attribute("aria-invalid", "true")
        page.get_by_role("button", name="تغییر شماره", exact=True).click()
        expect(page.locator("[data-inline-phone]")).to_be_visible()
        page.get_by_role("button", name="دریافت کد ورود", exact=True).click()
        # The step shows while the code is on its way; it can be typed once it was sent.
        expect(page.locator("[data-inline-code] .otp__cell").first).to_be_focused()
        page.keyboard.type("000000")
        expect(page.locator("[data-login-status]")).to_contain_text("کد ورود اشتباه است")
        page.wait_for_function("() => document.querySelector('.otp__cell').value === ''")
        expect(page.locator(".otp__cell").first).to_be_focused()
        page.keyboard.type("۱۲۳۴۵۶")
        expect(page.locator("#checkout-form")).to_be_visible()
        assert cart.items.get().quantity == 2
        cookies = {row["name"]: row["value"] for row in context.cookies()}
        assert cookies[settings.SESSION_COOKIE_NAME] != guest_key
        assert page.locator('[name="activation_consent"]').count() == 0
        screenshot(page, "review", width, tmp_path)
        page.get_by_label("کد تخفیف", exact=True).fill("WRONG")
        page.get_by_role("button", name="اعمال کد تخفیف").click()
        refusal = page.locator("[data-checkout-error]")
        expect(refusal).to_contain_text("این کد تخفیف درست نیست")
        # Focused for screen readers only: no focus ring drawn over the red bar.
        expect(refusal).to_be_focused()
        expect(refusal).to_have_css("outline-style", "none")
        assert not page.get_by_role("button", name="ثبت سفارش", exact=True).count()
        screenshot(page, "discount-error", width, tmp_path)
        with page.expect_navigation():
            page.get_by_role("button", name="حذف کد تخفیف").click()
        answer = page.get_by_role("status").filter(has_text="کد تخفیف حذف شد")
        expect(answer).to_be_focused()
        expect(answer).to_have_css("outline-style", "none")
        # Applying and removing were answered with a redirect: Back is a page, not a resend.
        page.go_back()
        expect(page.locator("#checkout-form")).to_be_visible()
        page.go_forward()
        expect(page.locator("#checkout-form")).to_be_visible()
        Plan.objects.filter(pk=plan.pk).update(sale_price=250000)
        page.get_by_role("button", name="ثبت سفارش", exact=True).click()
        expect(page.locator("[data-checkout-error]")).to_contain_text("تغییر کرده است")
        assert page.locator('[name="activation_consent"]').count() == 0
        expect(page.locator(".cart-summary__total")).to_contain_text("۵۰۰,۰۰۰")
        screenshot(page, "stale", width, tmp_path)
        page.get_by_role("button", name="ثبت سفارش", exact=True).focus()
        page.get_by_role("button", name="ثبت سفارش", exact=True).click()
        expect(page).to_have_url(
            live_server.url + reverse("order-detail", args=[Order.objects.get().order_number])
        )
        assert Order.objects.get().total_amount == 500000 and not cart.items.exists()
        assert not errors and len(sms.outbox) == 1
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_no_javascript_signin_returns_to_checkout_and_can_submit(
    browser, live_server, buyer, plan, width, monkeypatch
):
    monkeypatch.setattr("apps.accounts.otp.secrets.randbelow", lambda limit: 123456)
    User.objects.filter(pk=buyer.pk).update(phone="09121230004", email="buyer@gmail.com")
    context, cart, _ = guest_context(browser, live_server, buyer, plan, width, javascript=False)
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("checkout"))
        page.get_by_label("شماره‌ی موبایل", exact=True).fill("09121230004")
        page.get_by_role("button", name="دریافت کد ورود", exact=True).click()
        expect(page).to_have_url(live_server.url + reverse("login-code-verify"))
        page.get_by_role("link", name="تغییر شماره", exact=True).click()
        page.get_by_role("button", name="دریافت کد ورود", exact=True).click()
        expect(page).to_have_url(live_server.url + reverse("login-code-verify"))
        page.locator("#id_code").fill("123456")
        page.get_by_role("button", name="ورود", exact=True).click()
        expect(page).to_have_url(live_server.url + reverse("checkout"))
        assert cart.items.get().quantity == 2
        assert page.get_by_role("checkbox").count() == 0
        page.get_by_role("button", name="ثبت سفارش", exact=True).click()
        assert Order.objects.count() == 1 and not cart.items.exists()
        assert len(sms.outbox) == 1
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_long_checkout_without_consent_and_empty_cart_remain_readable(
    browser, live_server, buyer, plan, width, tmp_path
):
    from apps.catalog.models import Product

    Product.objects.filter(pk=plan.product_id).update(
        name="اشتراک سالانه ChatGPT Plus با امکانات بیشتر"
    )
    client = Client()
    client.force_login(buyer)
    cart = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=cart, plan=plan)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("checkout"))
        assert page.get_by_role("checkbox").count() == 0
        tile = page.locator(".checkout-item .checkout-preview__art").bounding_box()
        card = page.locator(".checkout-item").first.bounding_box()
        assert tile["width"] >= 48 and tile["height"] >= 48
        assert card["x"] < tile["x"] and tile["x"] + tile["width"] < card["x"] + card["width"]
        assert card["y"] < tile["y"] and tile["y"] + tile["height"] < card["y"] + card["height"]
        button = page.get_by_role("button", name="ثبت سفارش", exact=True).bounding_box()
        # When the money is due is read before the button, and clear of it.
        deadline = page.locator(".checkout-pay").bounding_box()
        expect(page.locator(".checkout-pay")).to_contain_text("تا ۲۴ ساعت")
        assert button["y"] - (deadline["y"] + deadline["height"]) >= 12
        screenshot(page, "long-review", width, tmp_path)
        cart.items.all().delete()
        page.reload()
        expect(page.get_by_role("heading", name="سبد خرید شما خالی است")).to_be_visible()
        expect(page.get_by_role("link", name="دیدن سرویس‌ها")).to_be_visible()
        assert not page.locator("[data-checkout-error]").count()
        screenshot(page, "empty", width, tmp_path)
    finally:
        context.close()


@pytest.mark.parametrize("height", [844, 440])
def test_a_long_checkout_can_be_placed_while_a_field_has_the_cursor(
    browser, live_server, buyer, plan, height
):
    """From three products up the total and the button sit in a bar at the foot of a phone.
    440 is a window the keyboard has shrunk: there they stand in the page and leave it the room."""
    cart = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=cart, plan=plan)
    for title in ("دوم", "سوم"):
        extra = Plan.objects.create(
            product=plan.product,
            title=title,
            sale_price=plan.sale_price,
            cost_price=plan.cost_price,
            input_type=Plan.InputType.NONE,
            telegram_required=False,
        )
        CartItem.objects.create(cart=cart, plan=extra)
    with context_for(browser, live_server, buyer, 390) as context:
        page = context.new_page()
        page.set_viewport_size({"width": 390, "height": height})
        page.goto(live_server.url + reverse("checkout"))
        email = page.locator("#id_email")
        place = page.get_by_role("button", name="ثبت سفارش", exact=True)
        email.fill("not-an-address")
        place.click(timeout=5000)
        # The refusal puts the cursor in the wrong field, and the button is still there.
        expect(email).to_be_focused()
        expect(email).to_have_attribute("aria-invalid", "true")
        expect(page.locator(".cart-cta")).to_have_css(
            "position", "fixed" if height == 844 else "static"
        )
        email.fill("buyer@gmail.com")
        place.click(timeout=5000)
        page.wait_for_url("**/account/orders/*/")
