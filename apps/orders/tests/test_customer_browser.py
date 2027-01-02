from io import BytesIO

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from playwright.sync_api import expect

from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.services import OrderLine, place_order

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def context_for(browser, live_server, buyer, width, *, javascript=True):
    client = Client()
    client.force_login(buyer)
    context = browser.new_context(
        viewport={"width": width, "height": 1000}, java_script_enabled=javascript
    )
    context.add_cookies(browser_cookies(client, live_server.url))
    return context


def capture(page, name, width, folder):
    page.evaluate("document.fonts.ready")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.screenshot(path=str(folder / f"{name}-{width}.png"), full_page=True)


def open_section(page, name):
    """Press one of the links above the order's sections; only its section shows then."""
    page.locator(f'.order-nav a[href="#order-{name}"]').click()
    expect(page.locator(f"#order-{name}")).to_be_visible()
    expect(page.locator(".order-panel:visible")).to_have_count(1)


@pytest.mark.parametrize("width", [390, 1440])
def test_order_journey_invoice_png_tracking_and_whole_cancellation(
    browser, live_server, buyer, plan, width, tmp_path
):
    order = place_order(user=buyer, lines=[OrderLine(plan, 2)])
    context = context_for(browser, live_server, buyer, width)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(live_server.url + reverse("order-list"))
        expect(page.get_by_role("heading", name="سفارش‌ها", exact=True)).to_be_visible()
        capture(page, "list", width, tmp_path)
        page.locator(".order-link").click()
        expect(page).to_have_url(
            live_server.url + reverse("order-detail", args=[order.order_number])
        )
        expect(page.locator("main")).to_contain_text("۲ عدد")
        capture(page, "detail", width, tmp_path)
        page.get_by_role("link", name="مشاهده‌ی فاکتور").click()
        expect(page.get_by_role("heading", name="فاکتور سفارش", exact=True)).to_be_visible()
        capture(page, "invoice", width, tmp_path)
        with page.expect_download() as pending:
            page.get_by_role("button", name="دانلود تصویر فاکتور").click()
        download = pending.value
        target = tmp_path / f"invoice-export-{width}.png"
        download.save_as(target)
        with Image.open(BytesIO(target.read_bytes())) as image:
            assert image.format == "PNG" and image.width == 1200 and image.height > 600
            assert not image.getexif()
            assert buyer.email not in repr(image.info) and order.tracking_token not in repr(
                image.info
            )
        status = page.locator("[data-invoice-status]")
        expect(status.locator("[data-notice]")).to_have_attribute("data-notice", "success")
        expect(status.locator("[data-notice-body]")).to_have_text("تصویر فاکتور آماده شد.")
        expect(status.locator(".notice__label")).to_have_class("notice__label sr-only")
        assert status.aria_snapshot().count("موفق") == 1
        capture(page, "invoice-success", width, tmp_path)
        page.get_by_role("link", name="بازگشت به سفارش").click()
        page.locator("#order-cancel > summary").click()
        page.get_by_role("button", name="لغو سفارش", exact=True).click()
        # The card says it, so no flash repeats it above the card.
        expect(page.locator("#order-next-title")).to_contain_text("لغو کردید")
        expect(page.locator(".acct__main [role=status]")).to_have_count(0)
        capture(page, "cancelled", width, tmp_path)
        open_section(page, "tracking")
        page.locator("#order-share > summary").click()
        page.get_by_role("link", name="باز کردن لینک").click()
        expect(page.get_by_role("heading", name="وضعیت سفارش", exact=True)).to_be_visible()
        expect(page.locator("main")).to_contain_text("لغوشده")
        assert buyer.email not in page.content() and order.tracking_token not in page.content()
        capture(page, "tracking", width, tmp_path)
        assert not errors
    finally:
        context.close()


def test_invoice_remains_readable_without_javascript(browser, live_server, buyer, plan):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    context = context_for(browser, live_server, buyer, 390, javascript=False)
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("order-invoice", args=[order.order_number]))
        expect(page.get_by_role("heading", name="فاکتور سفارش", exact=True)).to_be_visible()
        expect(page.locator("[data-order-total]")).to_contain_text("۲۰۰,۰۰۰")
        expect(page.get_by_role("button", name="دانلود تصویر فاکتور")).to_be_hidden()
    finally:
        context.close()


def test_long_mixed_language_invoice_export_keeps_every_line_within_browser_limits(
    browser, live_server, buyer, plan
):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    context = context_for(browser, live_server, buyer, 390)
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("order-invoice", args=[order.order_number]))
        page.evaluate("""() => {
            const element = document.getElementById('invoice-data');
            const data = JSON.parse(element.textContent);
            data.lines = Array.from({length: 100}, (_, i) => ({...data.lines[0], name: 'نام محصول فارسی ChatGPT Plus ' .repeat(5), plan: 'VeryLongUnbrokenPlanIdentifier'.repeat(4) + i}));
            element.textContent = JSON.stringify(data);
        }""")
        with page.expect_download() as pending:
            page.get_by_role("button", name="دانلود تصویر فاکتور").click()
        with Image.open(pending.value.path()) as image:
            assert image.width > 300 and image.height > 5000
            assert image.width * image.height <= 16777216
            assert image.height < 32767
        expect(page.locator("[data-invoice-status] [data-notice-body]")).to_have_text(
            "تصویر فاکتور آماده شد."
        )
    finally:
        context.close()


def test_font_failure_keeps_html_and_offers_an_export_retry(browser, live_server, buyer, plan):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    context = context_for(browser, live_server, buyer, 390)
    page = context.new_page()
    downloads = []
    page.on("download", lambda download: downloads.append(download))
    page.route("**/static/fonts/**", lambda route: route.abort())
    try:
        page.goto(live_server.url + reverse("order-invoice", args=[order.order_number]))
        page.get_by_role("button", name="دانلود تصویر فاکتور").click()
        status = page.locator("[data-invoice-status]")
        expect(status).to_contain_text("دوباره دانلود را امتحان کنید")
        expect(status.locator(".notice__label")).to_have_text("خطا")
        expect(status.locator("svg use")).to_have_attribute("href", "#i-alert")
        expect(page.get_by_role("button", name="دانلود تصویر فاکتور")).to_be_enabled()
        expect(page.locator("[data-order-total]")).to_contain_text("۲۰۰,۰۰۰")
        assert not downloads
    finally:
        context.close()


def test_export_draws_each_mixed_order_line_status(browser, live_server, buyer, plan):
    from apps.orders.models import OrderItem

    order = place_order(user=buyer, lines=[OrderLine(plan, 2)])
    first, second = order.items.order_by("pk")
    OrderItem.objects.filter(pk=first.pk).update(
        status=OrderItem.Status.DELIVERED, delivered_at=timezone.now()
    )
    OrderItem.objects.filter(pk=second.pk).update(
        status=OrderItem.Status.CANCELLED,
        cancel_reason=OrderItem.CancelReason.CUSTOMER_BEFORE_PAYMENT,
    )
    context = context_for(browser, live_server, buyer, 390)
    page = context.new_page()
    page.add_init_script("""(() => {
        window.invoiceTexts = [];
        const draw = CanvasRenderingContext2D.prototype.fillText;
        CanvasRenderingContext2D.prototype.fillText = function(text, ...args) {
            window.invoiceTexts.push(text);
            return draw.call(this, text, ...args);
        };
    })();""")
    try:
        page.goto(live_server.url + reverse("order-invoice", args=[order.order_number]))
        with page.expect_download():
            page.get_by_role("button", name="دانلود تصویر فاکتور").click()
        texts = page.evaluate("window.invoiceTexts")
        assert "وضعیت: تحویل‌شده" in texts
        assert "وضعیت: لغوشده" in texts
    finally:
        context.close()


def test_export_draws_returned_and_owed_refund_sums(browser, live_server, buyer, plan):
    from apps.accounts.models import User
    from apps.orders.services import cancel_paid_item
    from apps.payments.models import Refund
    from apps.payments.services import execute_refunds, record_manual_payment

    operator = User.objects.create_superuser("invoice-browser-op@example.test")
    order = place_order(user=buyer, lines=[OrderLine(plan, 2)])
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="browser-ref-1"
    )
    first, second = order.items.order_by("pk")
    for item in (first, second):
        cancel_paid_item(
            order_id=order.pk,
            item_id=item.pk,
            actor=operator,
            expected_event_id=item.events.latest("pk").pk,
            reason="supply_failure",
            note="تأمین نشد",
        )
    executed_refund = Refund.objects.get(order_item=first)
    execute_refunds(
        order_id=order.pk,
        refund_ids=[executed_refund.pk],
        actor=operator,
        amount=executed_refund.amount,
        destination_kind="card",
        destination_last4="4321",
        bank_ref="browser-refund-1",
        executed_at=timezone.now(),
    )
    context = context_for(browser, live_server, buyer, 390)
    page = context.new_page()
    page.add_init_script("""(() => {
        window.invoiceTexts = [];
        const draw = CanvasRenderingContext2D.prototype.fillText;
        CanvasRenderingContext2D.prototype.fillText = function(text, ...args) {
            window.invoiceTexts.push(text);
            return draw.call(this, text, ...args);
        };
    })();""")
    try:
        page.goto(live_server.url + reverse("order-invoice", args=[order.order_number]))
        with page.expect_download():
            page.get_by_role("button", name="دانلود تصویر فاکتور").click()
        texts = page.evaluate("window.invoiceTexts")
        assert "مبلغ برگشتی: ۲۰۰,۰۰۰ تومان" in texts
        assert "در انتظار بازگشت وجه: ۲۰۰,۰۰۰ تومان" in texts
    finally:
        context.close()
