"""The order page in a browser: secrets open where they are needed, one form's answer never costs
another what was typed in it, and all of it works without a script."""

import pytest
from django.contrib.sessions.models import Session
from django.urls import reverse
from playwright.sync_api import expect

from apps.orders import services
from apps.orders.models import CredentialAccessLog, Delivery
from apps.orders.services import OrderLine
from apps.orders.tests.test_customer_browser import context_for
from apps.orders.tests.test_delivery import VALUE, deliver, queued
from apps.orders.tests.test_input_clock import act
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_order_work import GMAIL, on_gmail
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.orders.tests.test_replacement import ANSWER, REJECTION, claim, delivered, reject
from apps.orders.tests.test_request_answers import WORDS, ask

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.fixture
def panel(browser, live_server, operator):
    """Opens an order of the panel, and closes its browser at the end."""
    opened = []

    def go(order, *, width=1440, javascript=True, tail=""):
        context = context_for(browser, live_server, operator, width, javascript=javascript)
        opened.append(context)
        page = context.new_page()
        page.errors = []
        page.on("pageerror", lambda error: page.errors.append(str(error)))
        page.goto(live_server.url + reverse("admin:orders_order_changelist"))
        page.goto(live_server.url + reverse("admin:orders_order_change", args=[order.pk]) + tail)
        return page

    yield go
    for context in opened:
        context.close()


def seen():
    return list(CredentialAccessLog.objects.order_by("pk").values_list("target", flat=True))


def fits(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")


@pytest.mark.parametrize("width", [320, 390, 1440])
def test_the_gmail_opens_beside_the_delivery_once_and_stays(panel, buyer, plan, operator, width):
    """It was read on one page, remembered, and typed on another."""
    order, item = on_gmail(buyer, plan, operator)
    page = panel(order, width=width)
    gmail = page.locator("[data-revealed-input]")
    expect(gmail).to_have_text(GMAIL)
    fits(page)
    assert seen() == ["customer_input"]
    kept = page.evaluate("JSON.stringify([history.state, localStorage, sessionStorage])")
    assert GMAIL not in page.url and GMAIL not in kept
    # A refusal and the preview change the form alone: the Gmail stays and is not read again.
    page.get_by_label("عنوان ۱", exact=True).fill("رمز عبور")
    page.get_by_role("button", name="پیش‌نمایش", exact=True).click()
    expect(page.get_by_label("مقدار ۱", exact=True)).to_be_focused()
    expect(gmail).to_be_visible()
    page.get_by_label("مقدار ۱", exact=True).fill(VALUE)
    page.get_by_role("button", name="پیش‌نمایش", exact=True).click()
    expect(page.locator("[data-delivery-card]")).to_contain_text(VALUE)
    expect(gmail).to_be_visible()
    fits(page)
    page.get_by_role("button", name="ویرایش", exact=True).click()
    expect(page.get_by_label("مقدار ۱", exact=True)).to_have_value(VALUE)
    assert seen() == ["customer_input"]
    # Closed, it is gone from the page, and one press opens and records it again.
    page.get_by_role("button", name="بستن", exact=True).click()
    assert GMAIL not in page.content()
    page.get_by_role("button", name="نمایش اطلاعات", exact=True).click()
    expect(gmail).to_have_text(GMAIL)
    assert seen() == ["customer_input"] * 2
    assert not page.errors
    page.get_by_role("button", name="پیش‌نمایش", exact=True).click()
    page.get_by_role("button", name="ثبت تحویل", exact=True).click()
    expect(page.get_by_text("تحویل ثبت شد.")).to_be_visible()
    assert GMAIL not in page.content() and VALUE not in page.content()
    assert Delivery.objects.get().order_item_id == item.pk
    # Back leads to the list and never to a form that is used.
    page.go_back()
    expect(page.locator("#changelist")).to_be_visible()


@pytest.mark.parametrize("width", [320, 390, 1440])
def test_a_request_is_read_and_rejected_without_leaving_its_page(
    panel, buyer, plan, operator, width
):
    _, item = delivered(buyer, plan, operator)
    ask(item, buyer)
    page = panel(item.order, width=width)
    words = page.get_by_role("region", name="درخواست مشتری").get_by_text(WORDS)
    expect(words).to_be_visible()
    # The account he was given opens only when it is asked for.
    assert VALUE not in page.content() and seen() == ["claim_detail"]
    page.get_by_role("button", name="نمایش اطلاعات تحویل فعلی", exact=True).click()
    expect(page.locator("[data-delivery-card]")).to_contain_text(VALUE)
    assert seen() == ["claim_detail", "delivery"]
    # No answer is chosen for the operator, and only the chosen one's form is there.
    answers = page.get_by_role("radiogroup", name="پاسخ به درخواست")
    expect(answers.get_by_role("radio", checked=True)).to_have_count(0)
    fields = page.get_by_label("پاسخ به مشتری", exact=True)
    expect(fields).to_be_hidden()
    expect(page.get_by_label("عنوان ۱", exact=True)).to_be_hidden()
    answers.get_by_role("radio", name="رد درخواست").check()
    expect(fields).to_be_visible()
    expect(page.get_by_label("عنوان ۱", exact=True)).to_be_hidden()
    fits(page)
    page.get_by_label("یادداشت داخلی (اختیاری)", exact=True).fill(REJECTION)
    send = page.get_by_role("button", name="رد درخواست تعویض", exact=True)
    send.click()
    expect(fields).to_be_focused()
    expect(fields).to_have_attribute("aria-invalid", "true")
    expect(page.get_by_label("یادداشت داخلی (اختیاری)", exact=True)).to_have_value(REJECTION)
    expect(words).to_be_visible()
    fits(page)
    fields.fill(ANSWER)
    send.click()
    expect(page.get_by_text("درخواست تعویض رد شد.").first).to_be_visible()
    assert seen() == ["claim_detail", "delivery"] and not page.errors
    item.refresh_from_db()
    assert item.status == "DELIVERED" and item.events.latest("pk").note == REJECTION


def test_recording_one_thing_keeps_what_is_typed_in_another(panel, buyer, plan, operator):
    """The question to the customer was half written when the delay was recorded, and it was lost."""
    order, _ = on_gmail(buyer, plan, operator)
    page = panel(order)
    expect(page.locator("[data-revealed-input]")).to_have_text(GMAIL)
    page.get_by_label("عنوان ۱", exact=True).fill("رمز عبور")
    page.locator("summary", has_text="تأخیر در تحویل").click()
    page.locator("#delay-hours").select_option(index=3)
    page.locator("#delay-note").fill("تأمین‌کننده جواب نداد")
    page.get_by_role("button", name="ثبت تأخیر در تحویل", exact=True).click()
    expect(page.get_by_text("تأخیر ثبت شد. مهلت جدید تحویل:").first).to_be_visible()
    expect(page.get_by_label("عنوان ۱", exact=True)).to_have_value("رمز عبور")
    expect(page.locator("[data-revealed-input]")).to_have_text(GMAIL)
    assert seen() == ["customer_input"] and not page.errors
    # The page it drew is a fresh one: its next form is not refused as an old one.
    page.get_by_label("مقدار ۱", exact=True).fill(VALUE)
    page.get_by_role("button", name="پیش‌نمایش", exact=True).click()
    page.get_by_role("button", name="ثبت تحویل", exact=True).click()
    expect(page.get_by_text("تحویل ثبت شد.")).to_be_visible()


def test_an_order_that_moved_on_is_drawn_again_with_the_reason(panel, buyer, plan, operator):
    _, item = queued(buyer, plan, operator)
    page = panel(item.order)
    page.get_by_label("عنوان ۱", exact=True).fill("رمز عبور")
    page.get_by_label("مقدار ۱", exact=True).fill(VALUE)
    act(services.request_input, item, operator, question="نام کاربری را بفرستید.")
    page.get_by_role("button", name="پیش‌نمایش", exact=True).click()
    expect(page.get_by_role("alert").first).to_contain_text("نمی‌توانید برای این محصول")
    expect(page.locator("#order-now-title")).to_be_visible()
    expect(page.get_by_role("button", name="ثبت دریافت اطلاعات", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="پیش‌نمایش", exact=True)).to_have_count(0)
    assert not page.errors


def test_a_press_after_the_session_is_over_leads_to_the_sign_in(panel, buyer, plan, operator):
    _, item = queued(buyer, plan, operator)
    deliver(item, operator)
    page = panel(item.order)
    Session.objects.all().delete()
    page.get_by_role("button", name="نمایش اطلاعات تحویل", exact=True).click()
    page.wait_for_url(f"**{reverse('admin:login')}**")
    # Nothing was opened, and the way back is the order and not the address of a secret.
    assert not seen() and "reveal" not in page.url and str(item.order_id) in page.url


def test_a_press_that_does_not_reach_the_shop_says_so_and_loses_nothing(
    panel, buyer, plan, operator
):
    _, item = queued(buyer, plan, operator)
    page = panel(item.order)
    page.get_by_label("عنوان ۱", exact=True).fill("رمز عبور")
    page.get_by_label("مقدار ۱", exact=True).fill(VALUE)
    page.context.set_offline(True)
    preview = page.get_by_role("button", name="پیش‌نمایش", exact=True)
    preview.click()
    expect(page.locator("[data-send-error]")).to_contain_text("اینترنت را بررسی کنید")
    expect(page.get_by_label("مقدار ۱", exact=True)).to_have_value(VALUE)
    page.context.set_offline(False)
    preview.click()
    expect(page.locator("[data-delivery-card]")).to_contain_text(VALUE)


@pytest.mark.parametrize("width", [320, 390, 1440])
def test_the_records_take_turns_and_the_keyboard_goes_through_them(
    panel, buyer, plan, operator, width
):
    _, item = delivered(buyer, plan, operator)
    claim(item, operator)
    reject(item, operator)
    page = panel(item.order, width=width)
    tabs = page.get_by_role("tablist", name="جزئیات سفارش").get_by_role("tab")
    expect(tabs).to_have_count(3)
    shown = page.get_by_role("tabpanel")
    expect(shown).to_have_count(1)
    expect(shown).to_have_attribute("id", "order-requests")
    tabs.first.focus()
    # The next one stands to the left, so the left arrow leads to it.
    for key, name, panel_id in (
        ("ArrowLeft", "مبلغ و پرداخت", "order-money"),
        ("ArrowLeft", "تاریخچه", "order-history"),
        ("ArrowLeft", "درخواست‌های تعویض", "order-requests"),
        ("ArrowRight", "تاریخچه", "order-history"),
        ("Home", "درخواست‌های تعویض", "order-requests"),
        ("End", "تاریخچه", "order-history"),
    ):
        page.keyboard.press(key)
        tab = tabs.filter(has_text=name)
        expect(tab).to_be_focused()
        expect(tab).to_have_attribute("aria-selected", "true")
        assert tab.bounding_box()["height"] >= 44
        expect(shown).to_have_count(1)
        expect(shown).to_have_attribute("id", panel_id)
        expect(shown).to_have_accessible_name(tab.inner_text())
        fits(page)
    # One stop for the Tab key: from the chosen tab it goes on into its panel.
    assert page.locator('.order-tabs [role=tab][tabindex="0"]').count() == 1
    # An address that names a record opens it, and a reload keeps it.
    assert page.url.endswith("#order-history")
    page.reload()
    expect(shown).to_have_attribute("id", "order-history")
    assert not page.errors


@pytest.mark.parametrize("width", [320, 390, 1440])
def test_without_a_script_everything_is_there_and_nothing_opened(
    panel, buyer, plan, operator, width
):
    _, item = delivered(buyer, plan, operator)
    claim(item, operator)
    reject(item, operator)
    ask(item, buyer)
    page = panel(item.order, width=width, javascript=False)
    for name in ("requests", "money", "history"):
        expect(page.locator(f"#order-{name}")).to_be_visible()
    expect(page.get_by_role("button", name="کپی")).to_have_count(0)
    fits(page)
    assert not seen()
    page.get_by_role("region", name="درخواست مشتری").get_by_role(
        "button", name="نمایش توضیح مشتری"
    ).click()
    expect(page.get_by_text(WORDS)).to_be_visible()
    fits(page)
    page.get_by_role("link", name="بازگشت به سفارش").click()
    assert seen() == ["claim_detail"]
    expect(page.get_by_role("heading", name="پاسخ به درخواست")).to_be_visible()


@pytest.mark.parametrize("width", [390, 1440])
def test_whose_message_it_is_is_checked_over_the_transfer_that_is_being_typed(
    panel, buyer, plan, operator, width
):
    """The check was a page of its own, and what was typed of the transfer was lost on the way."""
    order, items = paid_order(buyer, operator, [OrderLine(plan, 1)])
    cancel(items[0], operator)
    page = panel(order, width=width)
    reference = page.locator("#id_bank_ref")
    reference.fill("TR-88")
    field = page.get_by_label("شناسه‌ی پشتیبانی سفارش", exact=True)
    answer = page.locator('[data-part="identifier"] [role=status]')
    for typed, said in (
        ("ABCD EFGH JK23", "این شناسه برای این سفارش نیست."),
        (order.support_identifier.grouped_token, "این شناسه برای همین سفارش است."),
    ):
        field.fill(typed)
        field.press("Enter")
        expect(answer).to_have_text(said)
        expect(answer).to_be_focused()
        expect(reference).to_have_value("TR-88")
        fits(page)
    assert answer.bounding_box()["y"] < reference.bounding_box()["y"]
    assert order.support_identifier.support_token not in page.content()
    assert not page.errors


def test_a_login_typed_for_one_product_never_lands_in_the_form_of_another(
    panel, buyer, plan, operator
):
    """Both products are delivered by a form of the same name. After the first one was answered in
    another way, the page opened the second with the first one's login, end and cost in it."""
    order, (first, second) = paid_order(buyer, operator, [OrderLine(plan, 2)])
    deliver(first, operator)
    claim(first, operator)
    page = panel(order, tail=f"?item={first.pk}")
    answers = page.get_by_role("radiogroup", name="پاسخ به درخواست")
    answers.get_by_role("radio", name="محصول جدید").check()
    page.get_by_label("عنوان ۱", exact=True).fill("رمز عبور")
    page.get_by_label("مقدار ۱", exact=True).fill(VALUE)
    answers.get_by_role("radio", name="رد درخواست").check()
    page.get_by_label("پاسخ به مشتری", exact=True).fill(ANSWER)
    page.get_by_role("button", name="رد درخواست تعویض", exact=True).click()
    expect(page.get_by_text("درخواست تعویض رد شد.").first).to_be_visible()
    form = page.locator('form[data-swap="delivery"]')
    expect(form).to_have_attribute(
        "action", reverse("admin:orders_order_deliver", args=[order.pk, second.pk])
    )
    # The first product's last titles may stand there, as on any new page; never its values.
    expect(page.get_by_label("مقدار ۱", exact=True)).to_have_value("")
    assert VALUE not in page.content() and not page.errors


def test_a_value_that_changed_is_opened_again_and_a_closed_one_stays_closed(
    panel, buyer, plan, operator
):
    """The old Gmail stayed on the page under the words of the new one."""
    order, item = on_gmail(buyer, plan, operator)
    page = panel(order)
    gmail = page.locator("[data-revealed-input]")
    expect(gmail).to_have_text(GMAIL)
    preview = page.get_by_role("button", name="پیش‌نمایش", exact=True)
    act(services.request_input, item, operator, question="این ایمیل را پیدا نکردیم.")
    act(services.submit_customer_input, item, buyer, customer_input="second@example.test")
    page.get_by_label("عنوان ۱", exact=True).fill("رمز عبور")
    page.get_by_label("مقدار ۱", exact=True).fill(VALUE)
    preview.click()
    expect(gmail).to_have_text("second@example.test")
    assert GMAIL not in page.content() and seen() == ["customer_input"] * 2
    expect(page.get_by_label("مقدار ۱", exact=True)).to_have_value(VALUE)

    # Closed by hand, it is not opened and logged again only because the page was drawn again.
    page.get_by_role("button", name="بستن", exact=True).click()
    act(services.delay_supply, item, operator, hours=24, note="دیرتر می‌رسد")
    version = page.locator(".order-page").get_attribute("data-version")
    preview.click()
    expect(page.locator(".order-page")).not_to_have_attribute("data-version", version)
    expect(page.get_by_text("وضعیت این محصول در همین فاصله عوض شد.").first).to_be_visible()
    expect(page.get_by_role("button", name="نمایش اطلاعات", exact=True)).to_be_visible()
    expect(gmail).to_have_count(0)
    preview.click()
    expect(page.locator("[data-delivery-card]")).to_contain_text(VALUE)
    assert seen() == ["customer_input"] * 2 and not page.errors
