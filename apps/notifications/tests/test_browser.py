from copy import deepcopy

import pytest

from apps.accounts.models import User
from apps.core.email import render_email
from apps.core.tests.test_panel_session import browser_cookies
from apps.core.views import EMAIL_PREVIEWS
from apps.notifications.models import Notification
from apps.notifications.services import discover_confirmations
from apps.notifications.tests.test_confirmation import another_order

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [390, 1440])
def test_confirmation_long_content_and_panel_states(
    browser, live_server, client, plan, width, tmp_path
):
    from playwright.sync_api import expect

    data = deepcopy(EMAIL_PREVIEWS["purchase_confirmation"])
    data["policies"][0]["body"] = (
        "متن کامل شرایط خرید Example Pro و جزئیات سفارش.\n\n" * 40
    ) + "پایان شرایط"
    _, _, html = render_email("purchase_confirmation", data)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    page = context.new_page()
    try:
        page.set_content(html)
        expect(page.locator("h1")).to_contain_text("ثبت شد")
        # However long the saved terms, the receipt carries none of them and links to the
        # order page's fold instead (owner, 2026-12-01).
        expect(page.get_by_text("پایان شرایط", exact=False)).to_have_count(0)
        expect(page.get_by_role("link", name="شرایط هنگام خرید")).to_be_visible()
        assert not page.locator("details").count()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=str(tmp_path / f"confirmation-long-{width}.png"), full_page=True)
        operator = User.objects.create_superuser("operator@example.test", "fixture-passphrase-792!")
        client.force_login(operator)
        context.add_cookies(browser_cookies(client, live_server.url))
        page.goto(live_server.url + "/admin/notifications/notification/")
        expect(page).to_have_url(live_server.url + "/admin/notifications/notification/")
        expect(page.get_by_role("heading", name="هنوز پیامی فرستاده نشده است")).to_be_visible()
        page.screenshot(
            path=str(tmp_path / f"confirmation-panel-empty-{width}.png"), full_page=True
        )
        another_order(plan, 1)
        another_order(plan, 2)
        discover_confirmations()
        Notification.objects.filter(pk=Notification.objects.last().pk).update(
            status="failed", next_attempt_at=None, attempts=6
        )
        page.reload()
        expect(page.locator("#result_list")).to_contain_text("در انتظار")
        expect(page.locator("#result_list")).to_contain_text("ناموفق")
        assert not page.locator('input[name="_selected_action"]').count()
        page.screenshot(
            path=str(tmp_path / f"confirmation-panel-states-{width}.png"), full_page=True
        )
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_order_email_previews(browser, live_server, settings, monkeypatch, width, tmp_path):
    from playwright.sync_api import expect

    settings.DEBUG = True
    context = browser.new_context(viewport={"width": width, "height": 1000})
    page = context.new_page()
    headings = {
        "payment_confirmed": "پرداخت تأیید شد",
        "payment_undone": "پرداخت این سفارش را اشتباهی ثبت کرده بودیم",
        "input_requested": "برای فعال‌سازی به اطلاعات شما نیاز داریم",
        "delivery_completed": "{product_name} تحویل شد",
        "replacement_rejected": "درخواست تعویض رد شد",
        "supply_delayed": "زمان تحویل تغییر کرد",
        "item_cancelled": "خرید لغو شد",
        "item_refunded": "بازگشت وجه انجام شد",
        "refund_returned": "واریز بازگشت وجه انجام نشد",
    }
    try:
        for name, heading in headings.items():
            for state in ("normal", "long"):
                data = dict(EMAIL_PREVIEWS[name])
                if state == "long":
                    if "product_name" in data:
                        data["product_name"] = "نام بلند محصول Example Pro " * 15
                    data["amount"] = 999999999999
                monkeypatch.setitem(EMAIL_PREVIEWS, name, data)
                url = f"{live_server.url}/dev/emails/{name}/"
                page.goto(url)
                expect(page).to_have_url(url)
                expected = (
                    heading.format(product_name=str(data["product_name"]).strip())
                    if "{product_name}" in heading
                    else heading
                )
                expect(page.get_by_role("heading", name=expected, exact=True)).to_be_visible()
                expect(page.get_by_role("link", name="مشاهده‌ی سفارش")).to_have_attribute(
                    "href", str(data["order_url"])
                )
                assert page.locator("html").get_attribute("dir") == "rtl"
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                page.screenshot(path=str(tmp_path / f"{name}-{state}-{width}.png"), full_page=True)
        monkeypatch.setitem(
            EMAIL_PREVIEWS,
            "item_cancelled",
            {
                **EMAIL_PREVIEWS["item_cancelled"],
                "amount": 0,
            },
        )
        page.goto(f"{live_server.url}/dev/emails/item_cancelled/")
        expect(page.get_by_text("این خرید بازگشت وجهی ندارد.")).to_be_visible()
        page.screenshot(path=str(tmp_path / f"cancelled-zero-{width}.png"), full_page=True)
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_notification_panel_types_and_states(
    browser, live_server, client, buyer, plan, width, tmp_path
):
    from playwright.sync_api import expect

    operator = User.objects.create_superuser("operator@example.test", "fixture-passphrase-792!")
    client.force_login(operator)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        panel = live_server.url + "/admin/notifications/notification/"
        page.goto(panel)
        expect(
            page.locator('#nav-sidebar-inner a[href="/admin/notifications/notification/"]')
        ).to_contain_text("پیام‌های سفارش")
        expect(page.get_by_role("heading", name="هنوز پیامی فرستاده نشده است")).to_be_visible()
        page.screenshot(path=str(tmp_path / f"messages-empty-{width}.png"), full_page=True)
        from apps.orders.tests.test_delivery import queued

        order, _ = queued(buyer, plan, operator)
        discover_confirmations()
        Notification.objects.filter(template_name="payment_confirmed").update(
            status="failed",
            attempts=1,
            next_attempt_at=None,
            last_error_class="SMTPDataError",
            smtp_code=550,
            text_body="جزئیات سفارش:\nhttps://premshop.ir/account/orders/1002/",
        )
        page.reload()
        expect(page.locator("#result_list")).to_contain_text("تأیید پرداخت")
        expect(page.locator("#result_list")).to_contain_text("ثبت سفارش")
        expect(page.locator("#result_list")).to_contain_text("ناموفق")
        assert not page.locator('input[name="_selected_action"]').count()
        page.screenshot(path=str(tmp_path / f"messages-mixed-{width}.png"), full_page=True)
        filtered = panel + "?template_name__exact=payment_confirmed"
        page.goto(filtered)
        expect(page).to_have_url(filtered)
        expect(page.locator("#result_list tbody tr")).to_have_count(1)
        expect(page.locator("#result_list")).to_contain_text("تأیید پرداخت")
        page.screenshot(path=str(tmp_path / f"messages-filtered-{width}.png"), full_page=True)
        # A filter that hides everything says so and offers the way back; the list is not empty.
        page.goto(panel + "?channel__exact=telegram")
        expect(page.get_by_role("heading", name="چیزی پیدا نکردیم")).to_be_visible()
        page.get_by_role("link", name="پاک کردن جستجو و فیلترها").click()
        expect(page.locator("#result_list tbody tr")).not_to_have_count(0)
        row = Notification.objects.get(order=order, template_name="payment_confirmed")
        page.goto(panel + f"{row.pk}/change/")
        expect(page.locator("#content")).to_contain_text("SMTPDataError")
        # A web address in the text ran past the edge of a phone, where the page cuts it off.
        edges = page.locator(".message-text").evaluate(
            "e => [e, e.closest('.field-line')].map(n => n.getBoundingClientRect().left)"
        )
        assert edges[0] >= edges[1], edges
        assert not page.locator('input[name="_save"]').count()
        assert not page.locator("a.deletelink").count()
        page.screenshot(path=str(tmp_path / f"message-readonly-{width}.png"), full_page=True)
    finally:
        context.close()
