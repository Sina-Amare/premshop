from datetime import timedelta

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.models import Order
from apps.orders.services import OrderLine, place_order
from apps.payments.services import record_manual_payment

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def test_the_two_links_of_a_payment_stand_apart_on_a_phone(open_panel, buyer, plan):
    """The places of the order and of its customer overlapped, and the lower one took the press."""
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    operator = User.objects.get(email="operator@example.test")
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="ref"
    )
    page = open_panel(reverse("admin:payments_payment_changelist"), 390)

    upper, lower = (
        page.locator(f"#result_list .field-{name}_linked a").bounding_box()
        for name in ("order", "customer")
    )

    assert upper["y"] + upper["height"] <= lower["y"], (upper, lower)
    assert min(upper["height"], lower["height"]) >= 44


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("language", ["fa", "en"])
def test_operator_records_payment_and_customer_sees_queue(
    browser, live_server, buyer, plan, width, language, tmp_path
):
    operator = User.objects.create_superuser("operator@example.test")
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    context.add_cookies(
        [{"name": settings.LANGUAGE_COOKIE_NAME, "value": language, "url": live_server.url}]
    )
    action = "ثبت پرداخت" if language == "fa" else "Record the payment"
    amount_label = "مبلغ دریافتی (تومان)" if language == "fa" else "Amount received (toman)"
    reference_label = "شماره‌ی پیگیری بانک" if language == "fa" else "Bank reference"
    mismatch = (
        "با مبلغ نهایی سفارش برابر باشد"
        if language == "fa"
        else "The amount received must equal the order's final amount."
    )
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def shot(name, url, landmark):
        assert page.url.endswith(url) and page.get_by_text(landmark, exact=True).first.is_visible()
        page.evaluate("document.fonts.ready")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=str(tmp_path / f"{name}-{width}.png"), full_page=True)

    try:
        detail = reverse("admin:orders_order_change", args=[order.pk])
        page.goto(live_server.url + detail)
        # The payment is what this order waits for, so its form stands open on the order's page.
        expect(page.locator("#id_amount")).to_be_visible()
        shot("unpaid", detail, amount_label)
        page.get_by_label(amount_label, exact=True).fill("199999")
        reference = "1234567890" * 6 + "1234"
        page.get_by_label(reference_label, exact=True).fill(reference)
        page.get_by_role("button", name=action, exact=True).click()
        expect(page.locator("#id_amount_error")).to_contain_text(mismatch)
        expect(page.locator("#id_bank_ref")).to_have_value(reference)
        # Only now does it say what to do with a sum that is not the order's.
        expect(page.locator("[data-differs]")).to_be_visible()
        shot("mismatch", detail, amount_label)
        page.locator("#id_amount").fill("200000")
        expect(page.locator("[data-differs]")).to_be_hidden()
        page.get_by_role("button", name=action, exact=True).click()
        expect(page.locator(".order-bank-reference")).to_have_text(reference)
        expect(page.get_by_role("button", name=action, exact=True)).to_have_count(0)
        shot("confirmed", detail, reference)
        client.force_login(buyer)
        context.add_cookies(browser_cookies(client, live_server.url))
        customer = reverse("order-detail", args=[order.order_number])
        page.goto(live_server.url + customer)
        expect(page.locator("#order-next .badge")).to_have_text("در حال آماده‌سازی")
        assert reference not in page.content()
        shot("customer", customer, "در حال آماده‌سازی")
        assert not errors
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_payment_actions_follow_eligibility_on_long_and_empty_orders(
    browser, live_server, buyer, plan, width, tmp_path
):
    plan.title = "پلن یک ماهه برای فعال‌سازی حساب شخصی با نام طولانی در سرویس Example Pro"
    plan.save()
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    operator = User.objects.create_superuser("operator@example.test")
    client = Client()
    client.force_login(operator)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    original = order.items.get().product_snapshot
    try:
        for state in ("expired", "telegram", "missing_input", "empty"):
            Order.objects.filter(pk=order.pk).update(
                unpaid_expires_at=timezone.now() + timedelta(hours=-1 if state == "expired" else 1)
            )
            facts = {**original}
            if state == "telegram":
                facts["telegram_required"] = True
            elif state == "missing_input":
                facts.update(input_type="email", requires_customer_input=True)
            order.items.update(product_snapshot=facts)
            current = order
            if state == "empty":
                current = Order.objects.create(user=buyer, subtotal=0, total_amount=0)
            detail = reverse("admin:orders_order_change", args=[current.pk])
            response = page.goto(live_server.url + detail)
            assert response.status == 200 and "no-store" in response.headers["cache-control"]
            assert page.url.endswith(detail)
            expect(page.get_by_role("tab", name="مبلغ و پرداخت", exact=True)).to_be_visible()
            # The form of an order that waits for it, and the way to it from one that was closed.
            role = "link" if state == "expired" else "button"
            expect(page.get_by_role(role, name="ثبت پرداخت", exact=True)).to_have_count(
                1 if state in ("expired", "telegram") else 0
            )
            page.evaluate("document.fonts.ready")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            page.screenshot(path=str(tmp_path / f"{state}-{width}.png"), full_page=True)
    finally:
        context.close()


def test_a_question_about_the_reference_takes_the_reader_to_it_and_one_press_answers(
    open_panel, buyer, plan
):
    operator = User.objects.get(email="operator@example.test")
    first, second = (
        place_order(
            user=User.objects.create_user(f"{name}@example.test"), lines=[OrderLine(plan, 1)]
        )
        for name in ("first", "second")
    )
    record_manual_payment(
        order_id=first.pk, actor=operator, amount=first.total_amount, bank_ref="TR-1"
    )
    page = open_panel(reverse("admin:orders_order_record_manual_payment", args=[second.pk]), 390)
    page.fill("#id_amount", str(second.total_amount))
    page.fill("#id_bank_ref", "TR-1")
    page.keyboard.press("Enter")
    question = page.locator(".order-final[role=alert]")
    expect(question).to_be_focused()
    expect(question).to_be_in_viewport()
    page.keyboard.press("Tab")
    expect(page.get_by_role("button", name="ثبت با همین مشخصات", exact=True)).to_be_focused()
    page.keyboard.press("Enter")
    page.wait_for_url(f"**{reverse('admin:orders_order_change', args=[second.pk])}*")
    assert second.payments.get().bank_ref == "TR-1"


@pytest.mark.parametrize("width", [390, 1440])
def test_the_owner_undoes_a_payment_from_the_orders_page_with_the_keyboard(
    open_panel, buyer, plan, width
):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    operator = User.objects.get(email="operator@example.test")
    payment = record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="R" * 60
    )
    page = open_panel(reverse("admin:orders_order_change", args=[order.pk]), width)
    words = "لغو ثبت پرداخت"

    def fits():
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

    page.locator("summary", has_text="این پرداخت اشتباه ثبت شده است").press("Enter")
    link = page.get_by_role("link", name=words, exact=True)
    assert link.bounding_box()["height"] >= 44
    link.focus()
    page.keyboard.press("Enter")
    note = page.locator("textarea[name=note]")
    expect(note).to_be_visible()
    fits()
    # An empty reason is asked for, with the reader on the field.
    page.get_by_role("button", name=words, exact=True).press("Enter")
    expect(note).to_have_attribute("aria-invalid", "true")
    expect(note).to_be_focused()
    page.keyboard.type("پول مال سفارش دیگری بود. " * 12)
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    page.wait_for_url("**/change/**")
    fits()
    expect(page.get_by_role("link", name=words, exact=True)).to_have_count(0)
    payment.refresh_from_db()
    assert payment.status == "undone"
