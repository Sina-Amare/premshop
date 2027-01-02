"""The operator's daily pages on a phone and a desktop, read by the shop's layout detector:
nothing cut, nothing over anything, no small target and no page wider than the screen."""

from datetime import timedelta
from pathlib import Path

import pytest
from django.contrib.sessions.models import Session
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.models import DiscountCode
from apps.orders.tests.test_delivery import deliver, queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel
from apps.orders.tests.test_queue_admin import make_order
from apps.orders.tests.test_replacement import claim
from apps.orders.tests.test_review_moderation import review_for

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

DETECT = (
    Path(__file__).parents[2].joinpath("core/tests/phone_layout.js").read_text(encoding="utf-8")
)
# On purpose: the highlight of the open page in the sidebar ends before the column's edge, and
# a long name in the top bar ends in dots, since the page under it says it in full.
MEANT = ("a.panel-nav-item", "text cut off: a.align-middle.inline-block")


@pytest.fixture
def shop(buyer, plan, operator):
    now = timezone.now()
    plan.title = "پلن یک ماهه با نام طولانی برای فعال‌سازی روی اکانت شخصی Example Pro"
    plan.save(update_fields=["title"])
    waiting, item = queued(buyer, plan, operator)
    owed, owed_item = queued(buyer, plan, operator)
    cancel(owed_item, operator)
    claimed, claimed_item = queued(buyer, plan, operator)
    deliver(claimed_item, operator)
    claimed_item.refresh_from_db()
    claim(claimed_item, operator)
    make_order(buyer, plan, due_at=now - timedelta(hours=1))
    asked = make_order(buyer, plan, "AWAITING_INPUT", input_requested_at=now)
    closed, closed_item = queued(buyer, plan, operator)
    deliver(closed_item, operator)
    review_for(buyer, plan, text="همه‌چیز خوب بود و زود تحویل گرفتم. " * 12)
    unpaid = make_order(buyer, plan, "PENDING_PAYMENT")
    code = DiscountCode.objects.create(code="NOROOZ", kind="percent", value=10, max_uses=20)
    orders, items = reverse("admin:orders_order_changelist"), "admin:orders_order_deliver"
    return [
        orders,
        f"{orders}?tab=all",
        f"{orders}?q=zzz",
        reverse("admin:orders_order_change", args=[waiting.pk]),
        reverse("admin:orders_order_change", args=[owed.pk]),
        reverse("admin:orders_order_change", args=[claimed.pk]),
        # Each answer to a request, and each record under the work.
        *(
            reverse("admin:orders_order_change", args=[claimed.pk]) + tail
            for tail in (
                "?answer=new",
                "?answer=reject",
                "?answer=cancel",
                "#order-money",
                "#order-history",
            )
        ),
        *(reverse("admin:orders_order_change", args=[one.pk]) for one in (asked, unpaid, closed)),
        reverse(items, args=[waiting.pk, item.pk]),
        reverse(items, args=[claimed.pk, claimed_item.pk]),
        reverse("admin:orders_order_support_lookup"),
        reverse("admin:orders_review_changelist"),
        reverse("admin:orders_discountcode_changelist"),
        reverse("admin:orders_discountcode_change", args=[code.pk]),
        reverse("admin:payments_payment_changelist"),
        reverse("admin:accounts_user_changelist"),
        reverse("admin:accounts_user_change", args=[buyer.pk]),
        reverse("admin:cms_page_changelist"),
    ]


def panel_page(browser, live_server, width):
    owner = User.objects.create_superuser("layout@example.test")
    client = Client()
    client.force_login(owner)
    context = browser.new_context(viewport={"width": width, "height": 900})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    page.goto(live_server.url + reverse("admin:index"))
    return page


@pytest.mark.parametrize("width", [320, 390, 1440])
def test_the_daily_pages_fit_the_screen(browser, live_server, shop, width):
    page = panel_page(browser, live_server, width)
    errors, found = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        for address in shop:
            page.goto(live_server.url + address)
            page.evaluate("document.fonts.ready")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), address
            found += [
                f"{address}: {one}"
                for one in page.evaluate(DETECT)
                if not any(meant in one for meant in MEANT)
            ]
    finally:
        page.context.close()
    assert not found, "\n".join(found)
    assert not errors


def test_a_phone_shows_several_orders_at_once(browser, live_server, buyer, plan, operator):
    for hours in (1, 2, 3, 4):
        make_order(buyer, plan, due_at=timezone.now() + timedelta(hours=hours))
    page = panel_page(browser, live_server, 390)
    try:
        page.goto(live_server.url + reverse("admin:orders_order_changelist"))
        rows = page.locator("#result_list tbody tr")
        expect(rows).to_have_count(4)
        for row in rows.all():
            box = row.bounding_box()
            assert box["height"] <= 160, "a row is not a card as tall as the screen"
            assert row.locator(".order-row-action").bounding_box()["height"] >= 44
    finally:
        page.context.close()


def test_the_codes_sentences_follow_the_picker(browser, live_server, plan):
    """The picker's choice counts as chosen only when the form is sent, so the sentences
    said no product was chosen while one was."""
    page = panel_page(browser, live_server, 1440)
    try:
        page.goto(live_server.url + reverse("admin:orders_discountcode_add"))
        page.select_option("#id_kind", "percent")
        page.locator("#id_value").press_sequentially("۲۰")
        page.select_option("#id_scope", "selected")
        summary = page.locator(".code-summary")
        expect(summary).to_contain_text("هنوز محصولی برای این کد انتخاب نشده است.")
        page.locator("#id_products_from").focus()
        page.locator("#id_products_from option", has_text=plan.product.name).dblclick()
        expect(summary).to_contain_text("۲۰ درصد از قیمت این محصولات کم می‌کند")
        expect(summary).to_contain_text(plan.product.name)
        assert not DiscountCode.objects.exists()
    finally:
        page.context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_the_products_of_a_code_are_moved_with_worded_buttons(browser, live_server, plan, width):
    """The two lists were moved between with two bare arrows of 16px."""
    page = panel_page(browser, live_server, width)
    try:
        page.goto(live_server.url + reverse("admin:orders_discountcode_add"))
        page.select_option("#id_scope", "selected")
        add = page.get_by_role("button", name="افزودن محصولات انتخاب‌شده", exact=True)
        remove = page.get_by_role("button", name="حذف محصولات انتخاب‌شده", exact=True)
        for button in (add, remove):
            expect(button).to_be_visible()
            expect(button).to_be_disabled()
            assert button.bounding_box()["height"] >= 44
        every, chosen = page.locator("#id_products_from"), page.locator("#id_products_to")
        for part in (every, chosen):
            assert part.bounding_box()["height"] >= 160, "several products at once"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        every.select_option(label=every.locator("option").first.inner_text())
        add.click()
        expect(chosen.locator("option")).to_have_count(1)
        chosen.select_option(label=chosen.locator("option").first.inner_text())
        remove.click()
        expect(chosen.locator("option")).to_have_count(0)
    finally:
        page.context.close()


@pytest.mark.parametrize("why", ["signed out", "server error", "offline"])
def test_a_summary_that_was_not_updated_says_so(browser, live_server, why):
    """The answer to a signed-out browser is the login page. It was drawn inside the box, over
    the code's form; and after an error the box kept the sentence of the old number."""
    code = DiscountCode.objects.create(code="SAVE", kind="percent", value=10)
    page = panel_page(browser, live_server, 1440)
    address = reverse("admin:orders_discountcode_summary")
    try:
        page.goto(live_server.url + reverse("admin:orders_discountcode_change", args=[code.pk]))
        box = page.locator(".code-summary [aria-live=polite]")
        expect(box).to_contain_text("۱۰ درصد")
        title = page.title()
        if why == "signed out":
            Session.objects.all().delete()
        elif why == "server error":
            page.route(f"**{address}", lambda route: route.fulfill(status=503, body="<h1>x</h1>"))
        else:
            page.route(f"**{address}", lambda route: route.abort())
        value = page.locator("#id_value")
        value.fill("25")
        failed = (
            "خلاصه به‌روز نشد. اتصال اینترنت را بررسی کنید. "
            "اگر از پنل خارج شده‌اید، وارد شوید و این صفحه را دوباره باز کنید."
        )
        expect(box).to_have_text(failed)
        expect(value).to_be_focused()
        expect(value).to_have_value("25")
        assert page.title() == title
        assert box.locator("form, input, link, h1").count() == 0
        if why == "signed out":
            # A new sign-in changes the token every form carries, so signing in is not enough:
            # the open form is refused until the page is opened again, as the line says.
            from apps.accounts import totp

            owner = User.objects.get(email="layout@example.test")
            owner.phone = "09121110001"
            owner.set_password("CorrectHorse!2026")
            owner.save()
            secret, _ = totp.provision_for_user(owner)
            other = page.context.new_page()
            other.goto(live_server.url + reverse("admin:index"))
            other.locator("input[name=username]").fill(owner.phone)
            other.locator("input[name=password]").fill("CorrectHorse!2026")
            other.locator("input[name=otp_code]").fill(totp.code_at(secret))
            other.locator("input[name=otp_code]").press("Enter")
            expect(other).to_have_url(live_server.url + reverse("admin:index"))
            with page.expect_response(f"**{address}") as refused:
                value.fill("30")
            assert refused.value.status == 403
            expect(box).to_have_text(failed)
            page.reload()
        else:
            page.unroute(f"**{address}")
        # The next change that gets its answer brings the sentences back.
        value.fill("35")
        expect(box).to_contain_text("۳۵ درصد")
        page.locator("[name=_save]").first.click()
        page.wait_for_url(live_server.url + reverse("admin:orders_discountcode_changelist"))
        code.refresh_from_db()
        assert code.value == 35
    finally:
        page.context.close()
