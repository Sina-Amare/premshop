"""The order page's sections in a browser: the address, the scroll, Back, and a second account."""

from itertools import pairwise

import pytest
from django.conf import settings as django_settings
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from apps.core.tests.test_accessibility_browser import context_for
from apps.orders.models import OrderSupportIdentifier
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.test_customer_delivery import code_from_mail, delivered
from apps.orders.tests.test_customer_delivery_browser import still_confirmed
from apps.orders.tests.test_delivery import VALUE
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_replacement import reject
from apps.orders.tests.test_request_answers import ask

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]
SHOWN = "() => [...document.querySelectorAll('.order-panel')].filter(p => p.offsetHeight).map(p => p.id)"


@pytest.fixture
def order_page(browser, live_server, buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    ask(item, buyer)
    reject(item, operator)
    context = context_for(browser, live_server, 390, buyer)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    url = live_server.url + reverse("order-detail", args=[order.order_number])
    yield page, url, item
    context.close()
    assert not errors, errors


def test_a_section_opens_in_place_and_the_address_names_it(order_page):
    page, url, _ = order_page
    page.goto("about:blank")
    page.goto(url)
    assert page.evaluate(SHOWN) == ["order-requests"]
    nav = page.locator(".order-nav")
    nav.scroll_into_view_if_needed()
    page.wait_for_timeout(600)
    before = nav.bounding_box()["y"]
    for name, section in (("خرید", "purchase"), ("پیگیری", "tracking"), ("تحویل", "delivery")):
        nav.get_by_role("link", name=name, exact=True).click()
        assert page.evaluate(SHOWN) == [f"order-{section}"]
        expect(nav.locator("[aria-current]")).to_have_text(name)
        assert page.url == f"{url}#order-{section}"
    # The links stay under the finger, and one Back leaves the order.
    assert abs(nav.bounding_box()["y"] - before) <= 1
    page.reload()
    assert page.evaluate(SHOWN) == ["order-delivery"]
    page.go_back()
    assert page.url == "about:blank"


@pytest.mark.parametrize(
    "anchor, section", [("order-conditions", "purchase"), ("order-support-replace", None)]
)
def test_an_address_opens_the_fold_it_names(order_page, anchor, section):
    page, url, _ = order_page
    page.goto(f"{url}#{anchor}")
    expect(page.locator(f"#{anchor}")).to_have_attribute("open", "")
    expect(page.locator(f"#{anchor}>summary")).to_be_in_viewport()
    if section:
        assert page.evaluate(SHOWN) == [f"order-{section}"]


def test_a_link_to_a_request_opens_its_section(order_page):
    page, url, item = order_page
    page.goto(f"{url}#order-delivery")
    page.get_by_role("link", name="درخواست تعویض بدهید").click()
    assert page.evaluate(SHOWN) == ["order-requests"]
    assert page.url.endswith(f"#request-item-{item.pk}")
    assert page.evaluate("document.activeElement.id") == f"request-item-{item.pk}"


def test_every_section_is_read_in_turn_without_javascript(
    browser, live_server, buyer, plan, operator
):
    order, _ = delivered(buyer, plan, operator)
    client = Client()
    client.force_login(buyer)
    context = browser.new_context(java_script_enabled=False)
    context.add_cookies(
        [
            {
                "name": django_settings.SESSION_COOKIE_NAME,
                "value": client.session.session_key,
                "url": live_server.url,
            }
        ]
    )
    try:
        page = context.new_page()
        page.goto(live_server.url + reverse("order-detail", args=[order.order_number]))
        for section in ("delivery", "requests", "purchase", "tracking"):
            expect(page.locator(f"#order-{section}")).to_be_visible()
    finally:
        context.close()


def test_opened_details_leave_the_screen_when_the_customer_signs_out_in_another_tab(
    browser, live_server, buyer, plan, operator, monkeypatch
):
    still_confirmed(monkeypatch)
    order, _ = delivered(buyer, plan, operator)
    context = context_for(browser, live_server, 390, buyer)
    try:
        page = context.new_page()
        page.goto(live_server.url + reverse("order-detail", args=[order.order_number]))
        page.get_by_role("button", name="نمایش اطلاعات تحویل", exact=True).click()
        expect(page.locator("main")).to_contain_text(VALUE)
        other = context.new_page()
        other.goto(live_server.url + reverse("account"))
        other.get_by_text("خروج از حساب", exact=True).first.click()
        other.get_by_role("button", name="بله، خروج از حساب").click()
        other.wait_for_load_state()
        expect(page.locator("body")).not_to_contain_text(VALUE)
    finally:
        context.close()


def test_sending_a_code_again_opens_when_the_server_takes_it(
    browser, live_server, buyer, plan, operator, settings
):
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-15"
    order, _ = delivered(buyer, plan, operator)
    context = context_for(browser, live_server, 390, buyer)
    try:
        page = context.new_page()
        page.clock.install()
        page.goto(live_server.url + reverse("order-detail", args=[order.order_number]))
        page.get_by_role("button", name="فرستادن کد به ایمیل").click()
        again = page.get_by_role("button", name="ارسال دوباره")
        expect(again).to_be_disabled()
        expect(again).to_have_text("ارسال دوباره (۶۰)")
        page.clock.run_for(61_000)
        expect(again).to_be_enabled()
        expect(again).to_have_text("ارسال دوباره")
    finally:
        context.close()


def test_an_emailed_code_that_no_longer_works_here_says_so(order_page):
    page, url, _ = order_page
    page.goto(f"{url}#code=123456")
    assert page.evaluate(SHOWN) == ["order-delivery"]
    expect(page.locator("#code-late")).to_be_visible()
    expect(page.locator("#code-late")).to_contain_text("کد جدید بگیرید")
    assert page.url == url
    page.reload()
    expect(page.locator("#code-late")).to_be_hidden()


def test_a_cancelled_code_is_not_asked_for_after_a_reload(
    browser, live_server, buyer, plan, operator, settings
):
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-15"
    order, _ = delivered(buyer, plan, operator)
    context = context_for(browser, live_server, 390, buyer)
    try:
        page = context.new_page()
        page.goto(live_server.url + reverse("order-detail", args=[order.order_number]))
        page.get_by_role("button", name="فرستادن کد به ایمیل").click()
        first = page.locator(".otp__cell").first
        expect(page.get_by_role("button", name="ارسال دوباره")).to_be_visible()
        wrong = "000000" if code_from_mail() != "000000" else "111111"
        for _ in range(5):
            expect(first).to_be_enabled()
            with page.expect_response("**/delivery/confirm/"):
                first.press_sequentially(wrong)
            expect(page.locator("#delivery-code-error")).to_be_visible()
        page.reload()
        step = page.locator("#delivery-step")
        expect(step).to_contain_text("بعد از ۵ بار اشتباه باطل شد")
        expect(step.locator("input[name=code]")).to_have_count(0)
        expect(step.get_by_role("button", name="ارسال دوباره")).to_be_visible()
    finally:
        context.close()


def test_a_filed_request_is_answered_without_the_page_running_past_it(order_page):
    """The long form gives way to a short card: on the way to its notice the page must not show
    the footer first, nor glide back up over a thousand pixels."""
    page, url, item = order_page
    page.goto(f"{url}#order-requests")
    page.locator("details:has(input[name=reason])>summary").click()
    page.locator("input[name=reason]").first.check()
    button = page.get_by_role("button", name="ثبت درخواست تعویض")
    button.evaluate("b => b.scrollIntoView({block: 'center', behavior: 'instant'})")
    page.evaluate(
        "window.seen = []; (function look() { window.seen.push(scrollY);"
        " requestAnimationFrame(look); })()"
    )
    before = page.evaluate("scrollY")
    button.evaluate("b => b.click()")
    notice = page.get_by_role("status").filter(has_text="درخواست تعویض ثبت شد")
    expect(notice).to_be_in_viewport()
    page.wait_for_timeout(700)
    seen = page.evaluate("window.seen")
    assert max(seen) <= before + 1, "the page ran down past the answer"
    steps = [now - then for then, now in pairwise(seen) if abs(now - then) > 20]
    assert len(steps) == 1, f"the page glided: {steps}"
    item.refresh_from_db()
    assert item.status == "REPLACEMENT_REQUESTED"


def test_a_refusal_inside_a_section_is_red_like_every_other(order_page):
    page, url, _ = order_page
    page.goto(f"{url}#order-delivery")
    page.get_by_role("button", name="فرستادن کد به ایمیل").click()
    expect(page.get_by_role("button", name="ارسال دوباره")).to_be_visible()
    page.locator(".otp__cell").first.press_sequentially(
        "000000" if code_from_mail() != "000000" else "111111"
    )
    error = page.locator("#delivery-code-error")
    expect(error).to_be_visible()
    assert error.evaluate("e => getComputedStyle(e).color") == "rgb(153, 27, 27)"


@pytest.mark.parametrize("unpaid", [False, True])
def test_a_new_support_identifier_is_in_view_with_its_notice(
    browser, live_server, buyer, plan, operator, unpaid
):
    """It stands in the support box, or in the order's card where it is part of the next step."""
    if unpaid:
        order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    else:
        order, _ = delivered(buyer, plan, operator)
    context = context_for(browser, live_server, 390, buyer)
    try:
        page = context.new_page()
        page.goto(live_server.url + reverse("order-detail", args=[order.order_number]))
        fold = page.locator("#order-support-replace")
        fold.locator("summary").evaluate("s => s.scrollIntoView({block: 'center'})")
        fold.locator("summary").click()
        fold.get_by_role("button").click()
        expect(
            page.get_by_role("status").filter(has_text="شناسه‌ی پشتیبانی جدید")
        ).to_be_in_viewport()
        new = OrderSupportIdentifier.objects.get(order=order).grouped_token
        shown = page.locator(".order-support-identifier")
        expect(shown).to_have_text(new)
        expect(shown).to_be_in_viewport()
    finally:
        context.close()


def test_a_cancelled_order_says_so_where_the_keyboard_is(browser, live_server, buyer, plan):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    context = context_for(browser, live_server, 390, buyer)
    try:
        page = context.new_page()
        page.goto(live_server.url + reverse("order-detail", args=[order.order_number]))
        fold = page.locator("#order-cancel")
        fold.locator("summary").click()
        fold.get_by_role("button", name="لغو سفارش").click()
        title = page.locator("#order-next-title")
        expect(title).to_contain_text("لغو کردید")
        expect(title).to_be_focused()
        expect(title).to_be_in_viewport()
    finally:
        context.close()
