import re

import pytest
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_review_moderation import HOME_LABEL, panel_url, review_for

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize("width", [390, 1440])
def test_moderation_from_the_panel_home_through_history(
    browser, live_server, buyer, plan, operator, width, tmp_path
):
    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    queue = panel_url()
    home = reverse("admin:index")

    def check(name, url, locator):
        # The address may also carry the list it was opened from.
        expect(page).to_have_url(
            re.compile(re.escape(live_server.url + url) + r"([?&]return_to=.*)?$")
        )
        expect(locator).to_be_visible()
        page.evaluate("document.fonts.ready")
        assert page.locator("html").get_attribute("dir") == "rtl"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=str(tmp_path / f"{name}-{width}.png"), full_page=True)

    def open_history():
        # A phone keeps the links of the top bar behind one button.
        if width < 600:
            page.get_by_role("button", name="بیشتر", exact=True).click()
        page.get_by_role("link", name="تاریخچه", exact=True).press("Enter")

    try:
        page.goto(live_server.url + home)
        home_tile = page.get_by_role("link", name=HOME_LABEL, exact=False)
        expect(home_tile).to_have_count(0)
        check("home-empty", home, page.get_by_role("heading", name="کارهای منتظر رسیدگی"))
        page.goto(live_server.url + queue)
        check("queue-empty", queue, page.get_by_text("نظری در این فهرست نیست.", exact=True))

        product_name = "Netflix Pro 4K"
        plan.product.name = product_name
        plan.product.save(update_fields=["name"])
        row = review_for(buyer, plan, text=("همه‌چیز خوب بود. Sharp 4K " * 43)[:1000])
        detail = panel_url("change", row)
        page.goto(live_server.url + home)
        check("home-pending", home, home_tile)
        expect(home_tile).to_contain_text("۱")
        # Every line of the work is one full-width target, tall enough for a thumb.
        lines = page.locator(".work-line")
        expect(lines).not_to_have_count(0)
        boxes = lines.evaluate_all(
            "els => els.map(el => [el.offsetHeight, el.offsetWidth / el.closest('ul').clientWidth])"
        )
        assert all(height >= 44 and share > 0.98 for height, share in boxes), boxes
        home_tile.press("Enter")
        link = page.get_by_role("link", name=product_name)
        check("queue-pending", queue, link)
        link.press("Enter")
        publish = page.get_by_role("button", name="انتشار نظر")
        check("detail-pending", detail, publish)
        assert (
            page.locator(".review-copy").evaluate("(node) => getComputedStyle(node).direction")
            == "rtl"
        )
        # The irreversible hide form waits closed, and opens apart from the publish button.
        hide = page.get_by_role("button", name="پنهان کردن نظر")
        expect(hide).to_be_hidden()
        page.locator(".review-hide > summary").focus()
        page.keyboard.press("Enter")
        assert (
            hide.bounding_box()["y"]
            >= publish.bounding_box()["y"] + publish.bounding_box()["height"]
        )
        open_history()
        history = panel_url("history", row)
        nothing_yet = page.get_by_role("heading", name="هنوز تغییری ثبت نشده است")
        check("history-empty", history, nothing_yet)
        page.go_back()
        expect(publish).to_be_visible()
        stale = context.new_page()
        stale.goto(live_server.url + detail)
        publish.press("Enter")
        # A decision goes back to the list the review was opened from, where the next one waits.
        check("queue-decided", queue, page.get_by_text("نظر منتشر شد.", exact=True))
        published_queue = queue + "?status=published"
        page.goto(live_server.url + published_queue)
        check("queue-published", published_queue, link)
        link.press("Enter")
        check("detail-published", detail, page.get_by_text("منتشرشده", exact=True))
        stale.get_by_role("button", name="انتشار نظر").press("Enter")
        expect(
            stale.get_by_text("وضعیت نظر تغییر کرده است. صفحه را دوباره باز کنید.")
        ).to_be_visible()
        assert stale.url == live_server.url + detail
        stale.screenshot(path=str(tmp_path / f"detail-stale-{width}.png"), full_page=True)
        stale.close()

        page.locator(".review-hide > summary").focus()
        page.keyboard.press("Enter")
        reason = page.get_by_label("دلیل", exact=True)
        reason.focus()
        reason.press("End")
        expect(reason).to_have_value("private_information")
        hide = page.get_by_role("button", name="پنهان کردن نظر")
        hide.press("Enter")
        check("queue-hidden-one", published_queue, page.get_by_text("نظر پنهان شد.", exact=True))
        page.goto(live_server.url + detail)
        check(
            "detail-hidden",
            detail,
            page.get_by_text("این نظر پنهان شده است و دیگر نمی‌توانید منتشرش کنید."),
        )
        expect(hide).to_have_count(0)
        open_history()
        check("history", history, page.get_by_text("اطلاعات شخصی یا رمز ورود", exact=False))
        assert page.locator(".panel-history-scroll").evaluate(
            "(node) => node.scrollWidth <= node.clientWidth + 1"
        )
        hidden_queue = queue + "?status=hidden"
        page.goto(live_server.url + hidden_queue)
        check("queue-hidden", hidden_queue, link)
    finally:
        context.close()
