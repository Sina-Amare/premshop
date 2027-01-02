from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.core.tests.test_accessibility_browser import RUN_AXE, SERIOUS, STYLED, add_axe
from apps.orders.models import Delivery
from apps.orders.tests.test_customer_browser import capture, context_for, open_section
from apps.orders.tests.test_customer_claim import LABEL_A, A, B, C, delivered, submit
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_replacement import reject, replace

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize(
    "state",
    [
        "empty",
        "open",
        "rejected",
        "replaced",
        "expired",
        "invalid",
        "stale",
        "long",
        "no_end",
        "warranty",
        "other",
    ],
)
def test_customer_claim_states(browser, live_server, buyer, plan, operator, width, state, tmp_path):
    if state == "long":
        plan.product.name = (
            "اشتراک نمونه با نام بلند Example Pro برای خواندن اطلاعات سفارش و درخواست تعویض"
        )
        plan.product.save()
    order, item = delivered(
        buyer,
        plan,
        operator,
        warranty="none" if state == "expired" else "days_7",
        days=None if state == "no_end" else 30,
    )
    if state in ("open", "rejected", "replaced"):
        submit(item, buyer)
        if state == "rejected":
            reject(item, operator)
        elif state == "replaced":
            replace(item, operator, expires_at=timezone.localdate() + timedelta(days=30))
    if state in ("expired", "warranty"):
        Delivery.objects.filter(order_item=item).update(
            created_at=timezone.now() - timedelta(hours=49)
        )
    context = context_for(browser, live_server, buyer, width)
    page = context.new_page()
    try:
        target = live_server.url + reverse("order-detail", args=[order.order_number])
        page.goto(target)
        expect(page).to_have_url(target)
        # A request that waits or was just refused is what the page opens with.
        first = "requests" if state in ("open", "rejected") else "delivery"
        expect(page.locator(f"#order-{first}")).to_be_visible()
        open_section(page, "requests")
        box = page.locator(f'[data-claim-item="{item.pk}"]')
        expect(box).to_be_visible()
        if state == "open":
            expect(box.locator('[data-state="claim_open"]')).to_be_visible()
            assert box.locator("form").count() == 0
        elif state == "expired":
            expect(box).to_contain_text("مهلت درخواست تعویض گذشته است.")
        else:
            if state in ("rejected", "replaced"):  # asked before, so the form waits folded
                box.locator(".order-ask > summary").click()
            if state in ("rejected", "replaced"):
                expect(box.locator(f'[data-state="claim_{state}"]')).to_be_visible()
            if state == "no_end":
                assert box.locator('input[name="reason"]').count() == 3
                expect(box.locator(f'input[value="{A}"]')).to_be_visible()
                expect(box.locator(f'input[value="{C}"]')).to_be_visible()
            elif state == "warranty":
                assert box.locator('input[name="reason"]').count() == 2
                expect(box.locator(f'input[value="{C}"]')).to_be_visible()
            elif state == "other":
                box.locator('input[value="other"]').check()
                box.get_by_label("توضیح مشکل", exact=True).fill(
                    "پس از ورود، کد تأیید ایمیل اکانت را می‌خواهد."
                )
                box.get_by_label("آیدی تلگرام شما (اختیاری)", exact=True).fill("@buyer_tg")
            else:
                expect(box.locator(f'input[value="{A}"]')).to_be_visible()
                expect(box.locator(f'input[value="{B}"]')).to_be_visible()
            if state == "invalid":
                box.locator(f'input[value="{A}"]').evaluate(
                    "node => { node.checked = true; node.value = 'invalid'; }"
                )
                box.get_by_role("button", name="ثبت درخواست تعویض", exact=True).click()
                refusal = page.get_by_role("alert")
                expect(refusal).to_contain_text("یکی از دلیل‌ها را انتخاب کنید.")
                expect(refusal).to_be_focused()
            if state == "other":
                capture(page, "claim-other-filled", width, tmp_path)
                box.get_by_role("button", name="ثبت درخواست تعویض", exact=True).click()
                expect(page.locator('[data-state="claim_open"]')).to_be_visible()
                expect(page.locator("[data-claim-reason]")).to_have_text("مشکل دیگری دارد.")
            elif state == "stale":
                submit(item, buyer)
                reject(item, operator)
                box.locator(f'input[value="{A}"]').check()
                box.get_by_role("button", name="ثبت درخواست تعویض", exact=True).click()
                expect(page.get_by_role("alert")).to_contain_text("وضعیت این خرید تغییر کرده است")
        assert page.locator("html").get_attribute("dir") == "rtl"
        # From the top: a tab half under the site's fixed header is not a small button.
        page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
        add_axe(page)
        violations = page.evaluate(RUN_AXE, STYLED)["violations"]
        assert not [issue for issue in violations if issue["impact"] in SERIOUS]
        capture(page, f"claim-{state}", width, tmp_path)
        if state == "empty":
            page.evaluate("scrollTo(0, 0)")
            radio = box.locator(f'input[value="{A}"]')
            radio.focus()
            page.keyboard.press("Space")
            # From the reason, Tab reaches the words, the Telegram handle, then the button.
            page.keyboard.press("Tab")
            expect(box.get_by_label("توضیح مشکل", exact=True)).to_be_focused()
            page.keyboard.press("Tab")
            expect(box.get_by_label("آیدی تلگرام شما (اختیاری)", exact=True)).to_be_focused()
            page.keyboard.press("Tab")
            expect(box.get_by_role("button", name="ثبت درخواست تعویض", exact=True)).to_be_focused()
            page.keyboard.press("Enter")
            expect(page.locator('[data-state="claim_open"]')).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_panel_shows_claim_reason_and_customer_source(
    browser, live_server, buyer, plan, operator, width, tmp_path
):
    order, item = delivered(buyer, plan, operator)
    submit(item, buyer)
    context = context_for(browser, live_server, operator, width)
    page = context.new_page()
    try:
        target = live_server.url + reverse("admin:orders_order_deliver", args=[order.pk, item.pk])
        page.goto(target)
        # The address of the work opens the order's one page, with the request open.
        expect(page).to_have_url(target)
        claim = page.get_by_role("region", name="درخواست مشتری", exact=True)
        expect(claim.get_by_role("heading", name=LABEL_A.rstrip("."))).to_be_visible()
        expect(claim).to_contain_text("ثبت‌کننده: مشتری")
        capture(page, "claim-panel-open", width, tmp_path)
        # Said once: the records list the other requests of the order, and here there is none.
        expect(page.get_by_role("tab", name="درخواست‌های تعویض")).to_have_count(0)
        answers = page.get_by_role("region", name="پاسخ به درخواست", exact=True)
        assert claim.bounding_box()["y"] < answers.bounding_box()["y"]
        page.get_by_role("tab", name="تاریخچه", exact=True).click()
        expect(page.locator(".order-moments__note").filter(has_text=LABEL_A)).to_be_visible()
        capture(page, "claim-panel-history", width, tmp_path)
    finally:
        context.close()
