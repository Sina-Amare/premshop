import pytest
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Plan
from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.services import OrderLine, cancel_unpaid_item, place_order

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [390, 1440])
def test_order_panel_empty_populated_and_long_history(
    browser, live_server, buyer, plan, width, tmp_path
):
    operator = User.objects.create_superuser("operator@example.test")
    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        listing = reverse("admin:orders_order_changelist") + "?tab=all"
        page.goto(live_server.url + listing)
        assert page.url.endswith(listing)
        assert "سفارش‌ها" in page.locator("h1").first.inner_text()
        assert page.locator("#changelist").is_visible()
        page.screenshot(path=str(tmp_path / f"empty-{width}.png"), full_page=True)
        plan.title = "پلن یک ماهه برای فعال‌سازی حساب شخصی با نام طولانی در سرویس Example Pro"
        plan.input_type = Plan.InputType.EMAIL
        plan.max_quantity = 1
        plan.save()
        other = Plan.objects.create(
            product=plan.product,
            title="پلن بدون ورودی",
            sale_price=200000,
            cost_price=100000,
            max_quantity=2,
            input_type=Plan.InputType.NONE,
            telegram_required=False,
        )
        order = place_order(
            user=buyer,
            lines=[OrderLine(plan, 1, "never-render-this@example.test"), OrderLine(other, 2)],
        )
        cancel_unpaid_item(
            item_id=order.items.first().pk,
            actor=operator,
            note="لغو به درخواست مشتری؛ بررسی نام محصول و شرایط خرید ثبت‌شده.",
        )
        detail = reverse("admin:orders_order_change", args=[order.pk])
        page.goto(live_server.url + detail)
        page.evaluate("document.fonts.ready")
        assert page.url.endswith(detail)
        # The records take turns under the work, the money first.
        assert page.locator("#order-money").is_visible()
        page.get_by_role("tab", name="تاریخچه", exact=True).click()
        assert "تاریخچه‌ی سفارش" in page.locator("body").inner_text()
        page.screenshot(path=str(tmp_path / f"history-{width}.png"), full_page=True)
        page.get_by_role("tab", name="مبلغ و پرداخت", exact=True).click()
        assert "سرویس نمونه" in page.locator("body").inner_text()
        assert "never-render-this@example.test" not in page.content()
        assert page.locator("html").get_attribute("dir") == "rtl"
        assert page.evaluate("document.fonts.check('600 16px Estedad')")
        assert not page.locator('[name="_save"]').count()
        if width == 390:
            # Every product is a block of its own with its state, and the money follows them.
            assert page.locator(".order-product").count() == 3
            for product in page.locator(".order-product").all():
                assert product.locator(".order-status").is_visible()
            for label in ("قیمت تأمین هنگام خرید", "مبلغ نهایی"):
                assert page.locator(".order-money", has_text=label).first.is_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=str(tmp_path / f"detail-{width}.png"), full_page=True)
        page.goto(live_server.url + listing)
        assert page.locator("#result_list").is_visible()
        cancelled = page.locator('.order-status[data-state="CANCELLED"]:visible').first
        assert cancelled.is_visible()
        # Cancelled reads red with its cross (owner, 2026-11-11), not a delay's alert.
        assert cancelled.get_attribute("data-tone") == "problem"
        icon = cancelled.evaluate("el => getComputedStyle(el, '::before').content")
        assert "close" in icon, icon
        assert cancelled.evaluate("el => getComputedStyle(el).color") == "rgb(153, 27, 27)"
        page.screenshot(path=str(tmp_path / f"list-{width}.png"), full_page=True)
        assert not errors
    finally:
        context.close()


def test_the_order_list_and_page_keep_figures_whole_and_above_the_type_floor(
    browser, live_server, plan
):
    """At tablet width a phone number, an amount and a time stay on one line, and
    nothing on the order page is set below 12px."""
    plan.title = "پلن یک ماهه برای فعال‌سازی حساب شخصی با نام طولانی در سرویس Example Pro"
    plan.save()
    operator = User.objects.create_superuser("operator@example.test")
    buyer = User.objects.create_user("buyer@gmail.com", phone="09991110009")
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    cancel_unpaid_item(item_id=order.items.first().pk, actor=operator, note="لغو برای بررسی.")
    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": 768, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("admin:orders_order_changelist") + "?tab=all")

        def whole(selector):
            lines = page.locator(selector).first.evaluate("""el => {
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    return new Set([...range.getClientRects()].map(r => Math.round(r.top))).size;
                }""")
            assert lines == 1, f"{selector} wraps across {lines} lines"

        whole("td.field-customer .order-customer")
        whole(".field-number")
        detail = live_server.url + reverse("admin:orders_order_change", args=[order.pk])
        page.goto(detail)
        whole(".order-ledger__total dd")
        page.goto(f"{detail}#order-history")
        whole(".order-moments__head time")
        for selector in (
            ".order-moments__meta",
            ".order-moments__head time",
            ".order-facts dt",
            ".order-ledger small",
        ):
            size = page.locator(selector).first.evaluate(
                "el => parseFloat(getComputedStyle(el).fontSize)"
            )
            assert size >= 12, f"{selector} is {size}px"
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_discount_editor_errors_creation_and_read_only_usage(
    browser, live_server, plan, width, tmp_path
):
    from playwright.sync_api import expect

    from apps.orders.models import DiscountCode

    operator = User.objects.create_superuser("operator@example.test")
    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        url = reverse("admin:orders_discountcode_add")
        page.goto(live_server.url + url)
        assert page.url.endswith(url) and "کد تخفیف" in page.locator("h1").first.inner_text()
        assert page.locator("#discountcode_form").is_visible()
        page.locator("#id_code").fill("save")
        page.select_option("#id_kind", "fixed")
        page.select_option("#id_scope", "selected")
        page.locator("#id_value").fill("0")
        page.locator('[name="_save"]').click()
        expect(page.get_by_text("عددی بزرگ‌تر از صفر وارد کنید.", exact=True)).to_be_visible()
        # Named in the list of errors at the top, and at the field itself.
        products = page.locator(".errorlist").get_by_text(
            "محصول را در فهرست «محصولات قابل انتخاب» انتخاب کنید و «افزودن محصولات انتخاب‌شده»"
            " را بزنید.",
            exact=True,
        )
        expect(products).to_be_visible()
        text = page.locator("body").inner_text()
        assert "Choose" not in text and "Remove all" not in text
        assert "محصولات قابل انتخاب" in text and "محصولات انتخاب‌شده" in text
        assert page.locator('label[for="id_value"]').inner_text().startswith("میزان تخفیف")
        page.evaluate("document.fonts.ready")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=str(tmp_path / f"discount-errors-{width}.png"), full_page=True)
        page.locator("#id_value").fill("100")
        # Found by typing in the picker's search, then chosen by double-click.
        page.locator("#id_products_input").press_sequentially(plan.product.name[:4])
        # Focused first: clicking a list half below the fold scrolls the page, and the
        # second click of the double-click then lands beside the option.
        page.locator("#id_products_from").focus()
        page.locator("#id_products_from option", has_text=plan.product.name).dblclick()
        page.locator('[name="_save"]').click()
        page.wait_for_url("**/admin/orders/discountcode/")
        code = DiscountCode.objects.get(code="SAVE")
        assert code.scope == "selected" and list(code.products.all()) == [plan.product]
        page.goto(live_server.url + reverse("admin:orders_discountcode_change", args=[code.pk]))
        expect(page.locator("#id_code")).to_have_value("SAVE")
        assert not page.locator('[name="used_count"]').count()
        assert "اگر محدودیت ندارد، خالی بگذارید." in page.locator("body").inner_text()
        page.screenshot(path=str(tmp_path / f"discount-saved-{width}.png"), full_page=True)
    finally:
        context.close()


def test_discount_money_fields_take_persian_digits_and_show_toman(browser, live_server):
    operator = User.objects.create_superuser("operator@example.test")
    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": 1440, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        url = reverse("admin:orders_discountcode_add")
        page.goto(live_server.url + url)
        assert page.url.endswith(url)
        value, minimum = page.locator("#id_value"), page.locator("#id_min_order_amount")
        page.select_option("#id_kind", "fixed")
        value.press_sequentially("۵۰۰۰۰")
        minimum.press_sequentially("-۱۰")
        assert value.input_value() == "50000" and minimum.input_value() == "-10"
        assert value.evaluate("e => getComputedStyle(e).direction") == "ltr"
        preview = page.locator("#id_value + .money-preview")
        assert preview.inner_text() == "۵۰,۰۰۰ تومان"
        # A percent is not toman, so its preview goes.
        page.select_option("#id_kind", "percent")
        assert preview.is_hidden()
    finally:
        context.close()
