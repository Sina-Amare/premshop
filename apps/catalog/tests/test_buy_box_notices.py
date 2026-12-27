"""What checkout would say about a plan or the shop is said in the buy box first."""

from __future__ import annotations

import re
from decimal import Decimal

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.cart.models import CartItem
from apps.catalog.models import Category, Plan, Product
from apps.orders import holiday
from apps.orders.holiday import CHECKOUT_CLOSED, CHECKOUT_CLOSED_WITH_CART

TELEGRAM = "پس از پرداخت، برای فعال‌سازی این محصول باید در تلگرام با پشتیبانی هماهنگ کنید."
WIDTHS = pytest.mark.parametrize("width", [390, 1440])


@pytest.fixture
def product(db):
    category = Category.objects.create(name="موسیقی", slug="music")
    return Product.objects.create(
        category=category, name="Spotify Premium", slug="spotify", status=Product.Status.ACTIVE
    )


@pytest.fixture
def owner(db):
    return User.objects.create_superuser("owner@example.test")


def add_plan(product, title, *, telegram=False, **values) -> Plan:
    return Plan.objects.create(
        product=product,
        title=title,
        cost_price=1,
        sale_price=Decimal("200000"),
        sort_order=product.plans.count(),
        telegram_required=telegram,
        # Details are asked for once an order, so such a plan sells one at a time.
        **{
            "input_type": Plan.InputType.NONE,
            "max_quantity": 1 if "input_type" in values else 3,
            **values,
        },
    )


def notice(body: str, mark: str) -> str:
    """The text of the notice carrying `mark`, or nothing when it is hidden."""
    [(tag, inside)] = re.findall(rf"(<p[^>]*{mark}[^>]*>)(.*?)</p>", body, re.S)
    said = re.search(r"<span data-notice-body>(.*?)</span>", inside, re.S)
    assert said
    return "" if re.search(r"\shidden\b", tag) else said[1]


def start_holiday(owner):
    latest = holiday.Holiday.objects.order_by("-pk").first()
    return holiday.start(actor=owner, expected_latest=latest and latest.pk)


# --- A plan that is activated over Telegram ---------------------------------


@pytest.mark.parametrize("first, wanted, said", [(1, 0, True), (0, 0, False), (0, 1, True)])
def test_the_page_says_the_chosen_plan_needs_telegram(client, product, first, wanted, said):
    """Right before any script runs: for the first plan, or the one the link names."""
    plans = [
        add_plan(product, "یک ماهه", telegram=bool(first)),
        add_plan(product, "سه ماهه", telegram=not first),
    ]

    body = client.get(product.get_absolute_url(), {"plan": plans[wanted].pk}).content.decode()

    assert notice(body, 'id="telegram-note"') == (TELEGRAM if said else "")


def test_a_sold_out_plan_does_not_ask_for_telegram(client, product):
    add_plan(product, "یک ماهه", telegram=True, stock_quantity=0)
    url = product.get_absolute_url()
    assert notice(client.get(url).content.decode(), 'id="telegram-note"') == ""

    add_plan(product, "سه ماهه", telegram=False)
    assert notice(client.get(url).content.decode(), 'id="telegram-note"') == ""


def test_checkout_says_the_same_about_telegram(client, product):
    plan = add_plan(product, "یک ماهه", telegram=True)
    client.force_login(User.objects.create_user("buyer@example.test"))
    client.post("/cart/add/", {"plan": plan.pk})
    assert TELEGRAM in client.get("/checkout/").content.decode()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@WIDTHS
def test_the_telegram_notice_follows_the_plan(browser, live_server, product, width):
    add_plan(product, "یک ماهه")
    add_plan(product, "سه ماهه", telegram=True, input_type=Plan.InputType.EMAIL)
    add_plan(product, "شش ماهه", telegram=True)
    page = browser.new_page(viewport={"width": width, "height": 900})
    note, asks = page.locator("#telegram-note"), page.locator("#asks-hint")
    try:
        page.goto(live_server.url + product.get_absolute_url())
        expect(note).to_be_hidden()

        page.get_by_role("radio", name="سه ماهه").check()
        expect(note).to_be_visible()
        expect(note.locator("[data-notice-body]")).to_have_text(TELEGRAM)
        expect(asks).to_be_visible()
        # Someone who hears the page is told with the plan itself.
        expect(page.get_by_role("radio", name="سه ماهه")).to_have_accessible_description(
            re.compile(re.escape(TELEGRAM))
        )
        expect(page.get_by_role("radio", name="یک ماهه")).to_have_accessible_description("")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        page.get_by_role("radio", name="شش ماهه").check()
        expect(note).to_be_visible()
        expect(asks).to_be_hidden()
        # The button stands clear of what is said above it, one plan or many.
        gap = "([a, b]) => b.getBoundingClientRect().top - a.getBoundingClientRect().bottom"
        cta = page.locator(".buybox__cta")
        assert page.evaluate(gap, [note.element_handle(), cta.element_handle()]) >= 12

        page.get_by_role("radio", name="یک ماهه").check()
        expect(note).to_be_hidden()

        # Its plan sells out in an open page: nothing is left to say about it.
        page.get_by_role("radio", name="شش ماهه").check()
        product.plans.update(is_available=False)
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(cta).to_have_text("ناموجود")
        expect(note).to_be_hidden()
    finally:
        page.close()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("telegram", [True, False])
def test_without_javascript_the_first_plan_is_right(browser, live_server, product, telegram):
    add_plan(product, "یک ماهه", telegram=telegram)
    add_plan(product, "سه ماهه")
    context = browser.new_context(java_script_enabled=False)
    page = context.new_page()
    try:
        page.goto(live_server.url + product.get_absolute_url())
        expect(page.locator("#telegram-note")).to_be_visible(visible=telegram)
        # Nothing moves the notice here, so it leaves with the plan it is about.
        page.get_by_role("radio", name="سه ماهه").check()
        expect(page.locator("#telegram-note")).to_be_hidden()
    finally:
        context.close()


# --- A holiday ---------------------------------------------------------------


def test_the_product_page_says_no_order_can_be_placed_during_a_holiday(client, product, owner):
    plan = add_plan(product, "یک ماهه")
    url = product.get_absolute_url()
    assert notice(client.get(url).content.decode(), "data-holiday") == ""

    opened = start_holiday(owner)
    body = client.get(url).content.decode()
    assert notice(body, "data-holiday") == CHECKOUT_CLOSED
    assert body.index(CHECKOUT_CLOSED) < body.index("افزودن به سبد خرید</button>")

    # The cart still fills, and then the page says what checkout says about it.
    added = client.post("/cart/add/", {"plan": plan.pk}, headers={"accept": "application/json"})
    assert added.status_code == 200 and added.json()["holiday"] == CHECKOUT_CLOSED_WITH_CART
    said = notice(client.get(url).content.decode(), "data-holiday")
    assert said == CHECKOUT_CLOSED_WITH_CART
    assert said in client.get("/checkout/").content.decode()

    holiday.end(actor=owner, expected_open=opened.pk)
    assert notice(client.get(url).content.decode(), "data-holiday") == ""
    assert client.get("/cart/availability/", {"plan": plan.pk}).json()["holiday"] == ""


@pytest.mark.parametrize("state", ["sold_out", "unavailable", "draft"])
def test_a_page_with_nothing_to_buy_says_nothing_about_the_holiday(
    client, admin_client, product, owner, state
):
    add_plan(product, "یک ماهه", stock_quantity=0 if state == "sold_out" else None)
    if state != "sold_out":
        Product.objects.filter(pk=product.pk).update(
            status=state,
            short_description="پخش بدون تبلیغ.",
            aliases="اسپاتیفای",
            usage_notes="موضوعیت ندارد",
            delivery_type=Product.DeliveryType.READY_ACCOUNT,
        )
    start_holiday(owner)

    if state == "draft":
        response = admin_client.get(reverse("admin:catalog_product_saved", args=[product.pk]))
    else:
        response = client.get(product.get_absolute_url())

    assert response.status_code == 200
    assert CHECKOUT_CLOSED[:-1] not in response.content.decode()


def test_the_holiday_costs_the_product_page_one_query_and_the_lists_none(client, product, owner):
    plan = add_plan(product, "یک ماهه")
    client.post("/cart/add/", {"plan": plan.pk})
    start_holiday(owner)

    def asked(path: str) -> tuple[int, int]:
        client.get(path)
        with CaptureQueriesContext(connection) as queries:
            assert client.get(path).status_code == 200
        sql = [query["sql"] for query in queries]
        return (
            sum("orders_holiday" in query for query in sql),
            # The header already counts the cart; the notice reads that same count.
            sum("SUM(" in query and "cart_cartitem" in query for query in sql),
        )

    assert asked(product.get_absolute_url()) == (1, 1)
    for path in ("/", "/c/music/", "/search/?q=Spotify", "/faq/"):
        assert asked(path) == (0, 1), path


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@WIDTHS
def test_a_page_left_open_across_a_holiday_corrects_itself(
    browser, live_server, product, owner, width
):
    add_plan(product, "یک ماهه", telegram=True)
    page = browser.new_page(viewport={"width": width, "height": 900})
    notice, cta = page.locator("[data-holiday]"), page.locator(".buybox__cta")
    back = "document.dispatchEvent(new Event('visibilitychange'))"
    try:
        page.goto(live_server.url + product.get_absolute_url())
        expect(notice).to_be_hidden()

        opened = start_holiday(owner)
        page.evaluate(back)
        expect(notice).to_be_visible()
        expect(notice.locator("[data-notice-body]")).to_have_text(CHECKOUT_CLOSED)
        expect(notice).to_have_attribute("role", "status")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        # The page asks once more after an addition, and hears no other call until it is answered.
        with page.expect_request_finished(lambda sent: "/cart/availability/" in sent.url):
            cta.click()
        expect(page.locator(".v-cart__count")).to_have_text("۱")
        expect(notice.locator("[data-notice-body]")).to_have_text(CHECKOUT_CLOSED_WITH_CART)
        assert CartItem.objects.count() == 1

        holiday.end(actor=owner, expected_open=opened.pk)
        page.evaluate(back)
        expect(notice).to_be_hidden()
    finally:
        page.close()


def test_a_guest_reads_only_their_own_cart_in_the_holiday_notice(client, product, owner):
    plan = add_plan(product, "یک ماهه")
    client.post("/cart/add/", {"plan": plan.pk})
    start_holiday(owner)
    stranger = Client().get(product.get_absolute_url()).content.decode()
    assert notice(stranger, "data-holiday") == CHECKOUT_CLOSED
