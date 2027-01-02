"""One customer, several tabs: what one tab does, the others show, and waiting looks like waiting."""

import re
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.core import sms
from apps.core.tests.test_accessibility_browser import context_for
from apps.orders.models import OrderItem
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.test_customer_delivery import code_from_mail, delivered
from apps.orders.tests.test_customer_delivery_browser import still_confirmed
from apps.orders.tests.test_input_clock import operator as operator
from apps.payments.tests.test_browser import guest_context

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

CODE = "123456"
# What a browser says when the customer comes back to a tab.
RETURN = "window.dispatchEvent(new Event('focus'))"


@pytest.fixture(autouse=True)
def known_code(monkeypatch):
    monkeypatch.setattr("apps.accounts.otp.secrets.randbelow", lambda limit: int(CODE))


@pytest.fixture
def tabs(browser, live_server):
    """Opens tabs of one browser; any script error in one of them fails the test."""
    contexts, errors = [], []

    def start(user=None, width=390):
        if user is None:
            context = browser.new_context(viewport={"width": width, "height": 900})
        else:
            context = context_for(browser, live_server, width, user)
        contexts.append(context)

        def tab(path):
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(live_server.url + path)
            page.evaluate("window.stayed = true")
            return page

        return tab

    yield start
    for context in contexts:
        context.close()
    assert not errors, errors


def hold(page, path):
    """Keeps a request waiting, as a slow mail server does, until `held[0].continue_()`."""
    held = []
    page.route(
        f"**{path}", lambda r: held.append(r) if r.request.method == "POST" else r.continue_()
    )
    return held


def sign_in(page, phone):
    page.locator("main input[name=phone]").fill(phone)
    page.get_by_role("button", name="دریافت کد ورود").click()
    page.wait_for_url("**/login/code/verify/")
    expect(page.locator(".otp__cell").first).to_be_focused()
    page.keyboard.type(CODE)


@pytest.mark.parametrize("width", [390, 1440])
def test_an_email_confirmed_in_its_own_tab_shows_in_the_first(tabs, settings, width):
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-15"
    open_tab = tabs(User.objects.create_user(phone="09120000091"), width)
    first = open_tab(reverse("account"))
    card = first.locator("#account-email")
    held = hold(first, reverse("account"))
    first.get_by_label("ایمیل (اختیاری)").fill("new.buyer@gmail.com")
    first.get_by_role("button", name="فرستادن کد به ایمیل").click()

    # At once: the boxes, where the code goes, and no claim that it was sent.
    expect(card.get_by_role("status")).to_contain_text("در حال فرستادن کد…")
    expect(card.get_by_role("status")).to_contain_text("new.buyer@gmail.com")
    expect(card.locator(".otp__cell")).to_have_count(6)
    assert not mail.outbox
    first.wait_for_timeout(300)
    waiting = card.bounding_box()["height"]
    held[0].continue_()
    expect(card.get_by_role("status")).to_contain_text("فرستادیم")
    first.wait_for_timeout(300)
    assert abs(card.bounding_box()["height"] - waiting) <= 30, "the card jumped"

    link = re.search(r"/account/#code=\d{6}", mail.outbox[-1].body)[0]
    second = open_tab(link)
    expect(second.locator("#account-email")).to_contain_text("تأیید شده")
    # The tab that did it says so; the other one only shows it, without a reload.
    expect(second.get_by_text("ایمیل تأیید و ذخیره شد.")).to_be_visible()
    expect(card).to_contain_text("تأیید شده")
    expect(card.locator(".otp")).to_have_count(0)
    assert first.evaluate("window.stayed")


def test_a_refused_address_and_a_lost_line_bring_the_form_back(tabs, settings):
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-15"
    page = tabs(User.objects.create_user(phone="09120000092"))(reverse("account"))
    card = page.locator("#account-email")
    field = page.get_by_label("ایمیل (اختیاری)")
    send = page.get_by_role("button", name="فرستادن کد به ایمیل")

    held = hold(page, reverse("account"))
    field.fill("someone@yahoo.com")
    send.click()
    # It cannot be sent there, so nothing says that it is on its way.
    page.wait_for_timeout(100)
    expect(card.locator(".otp")).to_have_count(0)
    held.pop().continue_()
    expect(card.locator(".field__error")).to_be_visible()

    field.fill("new.buyer@gmail.com")
    send.click()
    expect(card.locator(".otp__cell")).to_have_count(6)
    held.pop().abort()
    expect(field).to_have_value("new.buyer@gmail.com")
    expect(send).to_be_enabled()
    expect(card.locator("[data-lost]")).to_be_visible()
    assert not mail.outbox


def test_signing_in_reaches_every_tab(tabs, live_server, plan):
    User.objects.create_user(phone="09120000093")
    open_tab = tabs()
    product = open_tab(plan.product.get_absolute_url())
    old = open_tab(reverse("login-code"))
    old.locator("main input[name=phone]").fill("09120000093")
    old.get_by_role("button", name="دریافت کد ورود").click()
    expect(old.locator(".otp__cell").first).to_be_focused()
    # The code's page took the place of the number's without a reload; Back and a reload still work.
    assert old.evaluate("window.stayed") and old.url.endswith(reverse("login-code-verify"))
    old.go_back()
    expect(old.locator("main input[name=phone]")).to_be_visible()
    old.goto(live_server.url + reverse("login-code-verify"))

    new = open_tab(reverse("login-code-verify"))
    new.locator(".otp__cell").first.focus()
    new.keyboard.type(CODE)
    new.wait_for_url("**/account/")

    expect(product.locator(".v-account")).to_contain_text("حساب کاربری")
    assert product.evaluate("window.stayed"), "a page being read must not reload"
    old.wait_for_url("**/account/")
    # Signing in changed the token behind every form; the old tab's forms carry the new one.
    with product.expect_response(lambda r: r.request.method == "POST") as answer:
        product.locator("main form[method=post] button[type=submit]").first.click()
    assert answer.value.status < 400


def test_signing_out_reaches_every_tab(tabs):
    open_tab = tabs(User.objects.create_user(phone="09120000094"), 1440)
    account, orders = open_tab(reverse("account")), open_tab(reverse("order-list"))
    orders.get_by_role("button", name="خروج از حساب", exact=True).click()
    orders.get_by_role("button", name="بله، خروج از حساب").click()
    account.wait_for_url(re.compile(reverse("login-code") + r"\?next="))


def test_what_is_being_typed_is_never_replaced(tabs):
    user = User.objects.create_user(phone="09120000095")
    open_tab = tabs(user)
    page = open_tab(reverse("account"))
    page.get_by_label("ایمیل (اختیاری)").fill("half.typed")
    User.objects.filter(pk=user.pk).update(email="other@gmail.com", email_confirmed=True)
    page.evaluate("localStorage.setItem('shop-news', 'x')")
    with page.expect_response("**/account/"):
        open_tab(reverse("account")).evaluate(
            "localStorage.setItem('shop-news', document.body.dataset.who + ' 1')"
        )
    page.wait_for_timeout(200)
    expect(page.get_by_label("ایمیل (اختیاری)")).to_have_value("half.typed")


def test_an_order_is_up_to_date_when_the_customer_comes_back(tabs, buyer, plan):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    page = tabs(buyer)(reverse("order-detail", args=[order.order_number]))
    shown = page.locator("#order-next .badge").inner_text()
    OrderItem.objects.filter(order=order).update(
        status=OrderItem.Status.CANCELLED, cancel_reason=OrderItem.CancelReason.EXPIRED_UNPAID
    )
    page.wait_for_timeout(2100)
    page.evaluate(RETURN)
    expect(page.locator("#order-next .badge")).not_to_have_text(shown)
    assert page.evaluate("window.stayed")


def test_a_page_opened_before_an_update_of_the_shop_is_loaded_whole(tabs, buyer, plan, settings):
    """The new content came into a page that still had the old styles and scripts: its sections
    stood one under another, and its tabs did nothing."""
    settings.GIT_COMMIT = "a" * 40
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    page = tabs(buyer)(reverse("order-detail", args=[order.order_number]))
    settings.GIT_COMMIT = "b" * 40
    page.wait_for_timeout(2100)
    page.evaluate(RETURN)
    # Nothing on it has changed, so there is nothing to bring up to date yet.
    page.wait_for_timeout(500)
    assert page.evaluate("window.stayed")
    OrderItem.objects.filter(order=order).update(
        status=OrderItem.Status.CANCELLED, cancel_reason=OrderItem.CancelReason.EXPIRED_UNPAID
    )
    page.wait_for_timeout(2100)
    page.evaluate(RETURN)
    expect(page.locator("body")).to_have_attribute("data-release", "b" * 12)
    page.wait_for_load_state()
    assert not page.evaluate("window.stayed")
    # A form that was sent from such a page shows its result the same way.
    settings.GIT_COMMIT = "c" * 40
    page.evaluate("window.stayed = true; window.inPlace.refresh()")
    expect(page.locator("body")).to_have_attribute("data-release", "c" * 12)
    assert not page.evaluate("window.stayed")


def test_the_delivery_stays_on_screen_while_the_customer_uses_it_elsewhere(
    tabs, buyer, plan, operator, monkeypatch
):
    """Copying a password means leaving the tab and coming back; the page answers a post."""
    order, _ = delivered(buyer, plan, operator)
    still_confirmed(monkeypatch)
    page = tabs(buyer)(reverse("order-detail", args=[order.order_number]))
    page.get_by_role("button", name="نمایش اطلاعات تحویل", exact=True).click()
    expect(page.locator("[data-customer-delivery]")).to_contain_text("delivered-secret")
    page.wait_for_timeout(2100)
    asked = []
    page.on("request", lambda request: asked.append(request.url))
    page.evaluate(RETURN)
    page.wait_for_timeout(300)
    expect(page.locator("[data-customer-delivery]")).to_contain_text("delivered-secret")
    assert not asked


def test_a_delivery_code_says_it_is_on_its_way_and_reaches_the_other_tab(
    tabs, buyer, plan, operator, mailoutbox
):
    order, _ = delivered(buyer, plan, operator)
    open_tab = tabs(buyer)
    path = reverse("order-detail", args=[order.order_number])
    first, second = open_tab(path), open_tab(path)
    held = hold(first, reverse("order-delivery-code", args=[order.order_number]) + "*")
    send = first.get_by_role("button", name="فرستادن کد به ایمیل")
    send.click()
    expect(first.locator("#delivery-step")).to_contain_text("در حال فرستادن کد…")
    expect(first.locator("#delivery-step .otp__cell")).to_have_count(6)
    held[0].continue_()
    expect(first.locator("#delivery-step [data-notice=success]")).to_be_visible()
    second.locator("#order-delivery .otp__cell").first.focus()
    second.keyboard.type(code_from_mail())
    # It opens where the code was typed; the other tab waits for its own press.
    expect(second.locator("[data-customer-delivery]")).to_be_visible()
    expect(first.get_by_role("button", name="نمایش اطلاعات تحویل")).to_be_visible()
    expect(first.locator("[data-customer-delivery]")).to_have_count(0)
    assert first.evaluate("window.stayed")


def test_standing_in_an_empty_code_box_keeps_the_place_when_the_page_is_brought_up_to_date(
    tabs, buyer, plan, operator, mailoutbox
):
    order, _ = delivered(buyer, plan, operator)
    page = tabs(buyer)(reverse("order-detail", args=[order.order_number]))
    page.get_by_role("button", name="فرستادن کد به ایمیل").click()
    cell = page.locator("#order-delivery .otp__cell").first
    expect(cell).to_be_focused()
    page.wait_for_timeout(2100)
    OrderItem.objects.filter(order=order).update(expires_at=timezone.now() + timedelta(days=3))
    stamp = page.locator("main").get_attribute("data-stamp")
    page.evaluate(RETURN)
    page.wait_for_function(
        "old => document.getElementById('main').dataset.stamp !== old", arg=stamp
    )
    expect(cell).to_be_focused()
    page.keyboard.type(code_from_mail())
    expect(page.locator("[data-customer-delivery]")).to_be_visible()


@pytest.mark.parametrize("late", [False, True])
def test_the_plain_field_never_flashes_and_still_comes_without_the_script(tabs, late):
    User.objects.create_user(phone="09120000096")
    page = tabs()(reverse("login-code"))
    page.locator("main input[name=phone]").fill("09120000096")
    page.get_by_role("button", name="دریافت کد ورود").click()
    expect(page.locator(".otp__cell").first).to_be_focused()
    waiting = []
    page.route("**/code-cells*.js", lambda route: waiting.append(route))
    page.reload(wait_until="commit")
    expect(page.locator(".otp__cell").first).to_be_visible()
    plain = page.locator("#code-form input[name=code]")
    button = page.locator("#code-submit")
    for spare in (plain, button):
        expect(spare).not_to_be_visible()
    card = page.locator(".auth-card").bounding_box()["height"]
    if late:
        for needed in (plain, button):
            expect(needed).to_be_visible(timeout=6000)
        expect(page.locator(".otp__cell").first).not_to_be_visible()
        return
    waiting[0].continue_()
    expect(page.locator(".otp__cell").first).to_be_focused()
    assert abs(page.locator(".auth-card").bounding_box()["height"] - card) <= 2, "the card jumped"


def test_a_lost_line_at_sign_in_says_so(tabs):
    page = tabs()(reverse("login-code"))
    page.route(
        f"**{reverse('login-code')}",
        lambda r: r.abort() if r.request.method == "POST" else r.continue_(),
    )
    page.locator("main input[name=phone]").fill("09121230009")
    page.get_by_role("button", name="دریافت کد ورود").click()
    expect(page.locator("[data-lost]")).to_contain_text("پاسخی از سایت نرسید")
    expect(page.locator("main input[name=phone]")).to_have_value("09121230009")
    expect(page.get_by_role("button", name="دریافت کد ورود")).to_be_enabled()


def test_a_refused_form_does_not_stay_once_its_owner_signed_out(tabs, buyer):
    """It answers a post, so only whose page it is can say that it must go."""
    page = tabs(buyer)(reverse("account"))
    page.evaluate("""() => { const f = document.querySelector('main input[name=email]').form;
        f.querySelector('[name=email]').value = 'no'; HTMLFormElement.prototype.submit.call(f) }""")
    expect(page.locator("main .acct")).to_have_attribute("data-live", "who")
    page.evaluate("window.stayed = true")
    page.context.clear_cookies()
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    page.wait_for_function("() => !window.stayed")
    expect(page.locator("main input[name=phone]")).to_be_visible()


def test_a_box_being_read_stays_open_when_the_order_changes(tabs, buyer, plan, operator):
    order, _item = delivered(buyer, plan, operator)
    page = tabs(buyer)(reverse("order-detail", args=[order.order_number]))
    page.evaluate("document.querySelectorAll('main details').forEach(d => { d.open = true })")
    was = page.locator("main details").count()
    stamp = page.locator("main").get_attribute("data-stamp")
    assert was
    OrderItem.objects.filter(order=order).update(expires_at=timezone.now() + timedelta(days=3))
    page.wait_for_timeout(2100)
    page.evaluate(RETURN)
    page.wait_for_function(
        "old => document.getElementById('main').dataset.stamp !== old", arg=stamp
    )
    assert page.locator("main details[open]").count() == was


@pytest.mark.parametrize("width", [390, 1440])
def test_the_checkout_shows_the_code_step_at_once(browser, live_server, buyer, plan, width):
    User.objects.filter(pk=buyer.pk).update(phone="09121230009", email="buyer@gmail.com")
    context, _, _ = guest_context(browser, live_server, buyer, plan, width)
    try:
        page, other = context.new_page(), context.new_page()
        for tab in (page, other):
            tab.goto(live_server.url + reverse("checkout"))
        held = hold(page, reverse("login-code"))
        page.get_by_label("شماره‌ی موبایل", exact=True).fill("09121230009")
        page.get_by_role("button", name="دریافت کد ورود", exact=True).click()
        expect(page.locator("[data-login-status]")).to_contain_text("در حال فرستادن کد…")
        expect(page.locator("[data-inline-code] .otp__cell").first).to_be_disabled()
        assert not sms.outbox
        held.pop().abort()
        expect(page.get_by_label("شماره‌ی موبایل", exact=True)).to_be_focused()
        expect(page.locator("[data-login-status]")).to_contain_text("پاسخی از سایت نرسید")
        page.get_by_role("button", name="دریافت کد ورود", exact=True).click()
        held.pop().continue_()
        expect(page.locator("[data-inline-code] .otp__cell").first).to_be_focused()
        page.keyboard.type(CODE)
        # Signed in here, so the other tab's checkout is this customer's too.
        for tab in (page, other):
            expect(tab.locator("#checkout-form")).to_be_visible()
    finally:
        context.close()
