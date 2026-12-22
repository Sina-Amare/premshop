from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.core.formatting import to_persian_digits
from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.tests.test_queue_admin import make_order

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("javascript", [True, False])
def test_queue_tabs_keyboard_search_and_delivery_shell(
    browser, live_server, buyer, plan, width, javascript, tmp_path
):
    operator = User.objects.create_superuser("queue-browser@example.test")
    client = Client()
    client.force_login(operator)
    context = browser.new_context(
        viewport={"width": width, "height": 1000}, java_script_enabled=javascript
    )
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    listing = reverse("admin:orders_order_changelist")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def check(name, landmark):
        assert page.url.startswith(live_server.url + listing)
        expect(page.get_by_text(landmark, exact=False).first).to_be_visible()
        page.evaluate("document.fonts.ready")
        assert page.locator("html").get_attribute("dir") == "rtl"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        if javascript:
            page.screenshot(path=str(tmp_path / f"{name}-{width}.png"), full_page=True)

    try:
        page.goto(live_server.url + listing)
        check("empty", "در صف تحویل")
        assert page.locator("#result_list tbody tr").count() == 0
        expect(page.get_by_text("سفارشی در صف تحویل نیست.", exact=False)).to_be_visible()
        plan.title = "پلن یک ماهه با نام طولانی برای فعال‌سازی روی اکانت شخصی Example Pro"
        plan.save(update_fields=["title"])
        now = timezone.now()
        order = make_order(buyer, plan, due_at=now - timedelta(hours=1))
        make_order(buyer, plan, due_at=now + timedelta(hours=2))
        make_order(buyer, plan, "AWAITING_INPUT", input_requested_at=now)
        paused = make_order(
            buyer,
            plan,
            "AWAITING_INPUT",
            input_requested_at=now - timedelta(days=1),
            sla_paused_at=now - timedelta(days=1),
            due_at=now - timedelta(days=1) + timedelta(hours=2),
        )
        make_order(buyer, plan, "PENDING_PAYMENT")
        page.reload()
        check("queued", "از مهلت گذشته")
        assert page.locator("#result_list tbody tr").count() == 2
        waiting = page.get_by_role("navigation", name="صف سفارش‌ها").get_by_role(
            "link", name="منتظر اطلاعات مشتری"
        )
        waiting.focus()
        page.keyboard.press("Enter")
        check("waiting", "پیگیری اطلاعات")
        expect(
            page.get_by_text("مهلت تحویل متوقف است، ۲ ساعت مانده", exact=False).first
        ).to_be_visible()
        assert page.locator('.order-queue-time[data-clock="overdue"]').count() == 0
        unpaid = page.get_by_role("navigation", name="صف سفارش‌ها").get_by_role(
            "link", name="منتظر پرداخت"
        )
        unpaid.focus()
        page.keyboard.press("Enter")
        check("unpaid", "مانده")
        page.locator("#searchbar").fill("پیدانمی‌شود")
        page.locator("#searchbar").press("Enter")
        expect(page.locator("#result_list tbody tr")).to_have_count(0)
        check("no-results", "منتظر پرداخت")
        assert "tab=unpaid" in page.url
        page.get_by_role("link", name="پاک کردن جستجو", exact=True).focus()
        page.keyboard.press("Enter")
        expect(page.locator("#result_list tbody tr")).to_have_count(1)
        page.goto(live_server.url + listing)
        page.locator("#searchbar").fill(to_persian_digits(order.order_number))
        page.locator("#searchbar").press("Enter")
        expect(page.locator("#result_list tbody tr")).to_have_count(1)
        page.goto(live_server.url + reverse("admin:orders_order_change", args=[paused.pk]))
        check("detail-paused", "متوقف")
        expect(page.get_by_role("button", name="ثبت دریافت اطلاعات")).to_be_visible()
        paging_buyer = User.objects.create_user("queue-paging@example.test")
        for _ in range(26):
            make_order(paging_buyer, plan, due_at=now + timedelta(hours=3))
        page.goto(live_server.url + listing + "?tab=queued&q=queue-paging")
        expect(page.locator("#result_list tbody tr")).to_have_count(25)
        expect(
            page.get_by_role("navigation", name="صفحه‌های سفارش‌ها").get_by_role(
                "link", name="۲", exact=True
            )
        ).to_be_visible()
        page.locator('a[href*="p=2"]').first.focus()
        page.keyboard.press("Enter")
        expect(page.locator("#result_list tbody tr")).to_have_count(1)
        assert "tab=queued" in page.url and "q=queue-paging" in page.url
        expect(page.locator('.order-queue-pagination [aria-current="page"]')).to_have_text("۲")
        check("pagination", "در صف تحویل")
        assert not errors
    finally:
        context.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_orders_live_search_updates_whole_queue_without_reload_or_losing_focus(
    browser, live_server, buyer, plan, width
):
    operator = User.objects.create_superuser("queue-live@example.test")
    other = User.objects.create_user("other-live@example.test", phone="09124445566")
    now = timezone.now()
    first = make_order(buyer, plan, due_at=now + timedelta(hours=2))
    make_order(other, plan, due_at=now + timedelta(hours=3))
    make_order(other, plan, "PENDING_PAYMENT")

    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    listing = reverse("admin:orders_order_changelist")
    try:
        page.goto(live_server.url + listing)
        expect(page.locator("#result_list tbody tr")).to_have_count(2)
        page.evaluate("window.__queueStayed = true")

        search = page.locator("#searchbar")
        search.click()
        search.fill(str(first.order_number))

        expect(page.locator("#result_list tbody tr")).to_have_count(1)
        expect(search).to_be_focused()
        # Tabs, counts, freshness link, pagination, and URL update together without reloading.
        expect(page.locator('.order-queue-tabs a[href*="tab=queued"] span')).to_have_text("۱")
        expect(page.locator('.order-queue-tabs a[href*="tab=unpaid"] span')).to_have_text("۰")
        expect(page.locator(".list-count")).to_contain_text("۱ سفارش")
        expect(page.locator("p.sr-only[role=status]")).to_have_text("۱ سفارش")
        expect(page.locator(".order-queue-as-of a", has_text="به‌روزرسانی")).to_have_attribute(
            "href", f"{listing}?q={first.order_number}"
        )
        assert f"q={first.order_number}" in page.url
        assert page.evaluate("window.__queueStayed === true")

        # Clear button restores the full queue in place while keeping focus.
        page.locator(".order-search-clear").click()
        expect(page.locator("#result_list tbody tr")).to_have_count(2)
        expect(search).to_be_focused()
        expect(page.locator('.order-queue-tabs a[href*="tab=unpaid"] span')).to_have_text("۱")
        assert page.evaluate("window.__queueStayed === true")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        assert not errors, errors
    finally:
        context.close()


def test_orders_live_search_shows_failure_and_enter_falls_back_to_form_submit(
    browser, live_server, buyer, plan
):
    """If the background live-search request fails, Orders shows an inline error and pressing
    Enter falls back cleanly to normal form submission."""
    operator = User.objects.create_superuser("queue-fallback@example.test")
    other = User.objects.create_user("other-fallback@example.test", phone="09127776655")
    now = timezone.now()
    target = make_order(buyer, plan, due_at=now + timedelta(hours=2))
    make_order(other, plan, due_at=now + timedelta(hours=3))

    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    listing = reverse("admin:orders_order_changelist")
    try:

        def fail_xhr(route):
            if route.request.headers.get("x-requested-with") == "XMLHttpRequest":
                route.fulfill(status=503, body="unavailable")
                return
            route.continue_()

        page.route(f"**{listing}*", fail_xhr)
        page.goto(live_server.url + listing)
        expect(page.locator("#result_list tbody tr")).to_have_count(2)

        search = page.locator("#searchbar")
        search.click()
        search.fill(str(target.order_number))

        error_notice = page.locator("[data-orders-live-error]")
        expect(error_notice).to_be_visible()
        expect(error_notice).to_contain_text("جستجوی زنده انجام نشد")
        # It says the rows under it are old, so it stands apart like every other failure.
        look = error_notice.evaluate("""node => {
            const style = getComputedStyle(node);
            return [style.backgroundColor, style.borderTopWidth];
        }""")
        assert look[0] != "rgba(0, 0, 0, 0)" and look[1] == "1px"

        # Pressing Enter falls back to normal GET form submission and loads the matching row.
        with page.expect_navigation(wait_until="load"):
            search.press("Enter")
        assert f"q={target.order_number}" in page.url
        expect(page.locator("#result_list tbody tr")).to_have_count(1)
        assert not errors, errors
    finally:
        context.close()


def test_a_click_on_a_column_heading_sorts_by_it(browser, live_server, buyer, plan):
    """The row's own link was stretched over the heading row too, so a press on «جمع نهایی»
    landed on the first column's link and sorted by the wrong thing."""
    operator = User.objects.create_superuser("sorting@example.test")
    client = Client()
    client.force_login(operator)
    make_order(buyer, plan)
    make_order(buyer, plan)
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        for name in ("orders_order", "accounts_user", "catalog_plan"):
            page.goto(live_server.url + reverse(f"admin:{name}_changelist") + "?tab=all")
            covered = page.evaluate("""() => {
                const links = [...document.querySelectorAll('#result_list thead th a.panel-sort')];
                return [links.length, links.filter(link => {
                    link.scrollIntoView({block: 'center', inline: 'center'});
                    const box = link.getBoundingClientRect();
                    const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
                    return !link.contains(hit);
                }).map(link => link.textContent.trim())];
            }""")
            assert covered[0] and not covered[1], (name, covered)

        page.goto(live_server.url + reverse("admin:orders_order_changelist") + "?tab=all")
        heading = page.locator("#result_list thead th a.panel-sort", has_text="جمع نهایی")
        wanted = heading.get_attribute("href")
        box = heading.bounding_box()
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.wait_for_url(f"**{wanted}")
        assert "o=" in wanted
    finally:
        context.close()
