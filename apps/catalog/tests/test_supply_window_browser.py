"""A plan's suppliers, worked on over the product's own form: nothing typed there is lost."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from typing import Any

import pytest
from django.contrib.sessions.models import Session
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Page, expect

from apps.accounts.models import User
from apps.catalog.models import Plan, PlanSupplierLink
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_plan_follows_supplier import (  # noqa: F401
    Suppliers,
    _link,
    plan,
    suppliers,
)
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.tests.test_panel_session import browser_cookies

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

OVERFLOW = "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
SHOTS = os.environ.get("WINDOW_SHOTS", "")


def _shot(page: Page, name: str) -> None:
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/{name}.png")


def _order(plan: Plan) -> list[str]:  # noqa: F811
    links = PlanSupplierLink.objects.filter(plan=plan).order_by("priority")
    return [link.supplier_item.supplier.key for link in links]


def _two(suppliers: Suppliers, plan: Plan) -> None:  # noqa: F811
    """The first has none, the second has it for half the time the plan is sold for."""
    _link(plan, suppliers.says("first", 6, 0, name="Probe 1 month", description="Warranty 25 days"))
    offer = suppliers.says(
        "second",
        5,
        4,
        name="Probe 14 days",
        description="Shelf life: 14 days\nWarranty: 1 day\nEmail | Password | Inbox",
    )
    _link(plan, offer)


@pytest.mark.parametrize("width", [390, 1440])
def test_everything_about_a_supplier_is_done_over_the_form(
    open_panel: Callable[..., Page], suppliers: Suppliers, plan: Plan, width: int  # noqa: F811
):
    _two(suppliers, plan)
    page = open_panel(reverse("admin:catalog_plan_change", args=[plan.pk]), width=width)
    title = page.locator("#id_title")
    title.fill("نام نیمه‌کاره")
    _shot(page, f"form-{width}")

    page.locator(".plan-supply__actions a").nth(1).click()
    window = page.locator("#supply-window")
    card = window.locator(".plan-supplier").nth(1)
    expect(card.locator(".link-terms__source")).to_contain_text("Shelf life: 14 days")
    expect(card).to_contain_text("این پیشنهاد ۱۴ روزه است و پلن ۳۰ روزه")
    expect(window.locator(".plan-facts")).to_contain_text("منتظر تأیید شماست")
    assert page.evaluate(OVERFLOW) <= 0
    expect(window.locator("[data-supply-close]")).to_be_in_viewport()
    _shot(page, f"card-{width}")

    card.locator("input[name$=delivery_hours]").fill("5")
    card.get_by_role("button", name="ذخیره‌ی شرایط").click()
    expect(window.locator("[data-supply-messages]")).to_contain_text("ذخیره شد")
    assert PlanSupplierLink.objects.get(plan=plan, priority=2).terms == {"delivery_hours": 5}
    _shot(page, f"saved-{width}")

    card.get_by_role("button", name=re.compile("انتخاب به‌عنوان اصلی")).click()
    expect(window.locator("[data-supply-messages]")).to_contain_text("عوض شد")
    assert _order(plan) == ["second", "first"]

    page.keyboard.press("Escape")
    expect(window).to_be_hidden()
    expect(title).to_have_value("نام نیمه‌کاره")
    expect(page.locator(".plan-supply__links li").first).to_contain_text("second")
    plan.refresh_from_db()
    assert plan.title != "نام نیمه‌کاره", "nothing here saves the form"


def test_a_supplier_is_found_and_linked_in_the_window(
    open_panel: Callable[..., Page], suppliers: Suppliers, plan: Plan  # noqa: F811
):
    """With nothing half written, closing the window brings the form as it is now."""
    offer = suppliers.says(
        "only", 6, 3, name="ChatGPT Plus 1 month", description="Full warranty, ready account"
    )
    page = open_panel(reverse("admin:catalog_product_change", args=[plan.product_id]))
    page.locator(".plan-supply").get_by_role("link", name="انتخاب تأمین‌کننده").click()
    window = page.locator("#supply-window")
    found = window.locator(".plan-find__list > li").first
    expect(found).to_contain_text("ChatGPT Plus 1 month")
    found.locator("summary").click()
    expect(found.locator(".supplier-desc")).to_contain_text("Full warranty")
    _shot(page, "find")

    window.get_by_role("searchbox").fill("no such thing")
    window.get_by_role("button", name="جستجو").click()
    expect(window.locator(".plan-find")).to_contain_text("پیشنهادی با این نام پیدا نکردیم")
    window.get_by_role("searchbox").fill("ChatGPT")
    page.keyboard.press("Enter")
    found.get_by_role("button", name=re.compile("اتصال")).click()

    card = window.locator(".plan-supplier")
    expect(card.locator(".link-terms__source")).to_contain_text("Full warranty")
    assert PlanSupplierLink.objects.get(plan=plan).supplier_item_id == offer.pk
    card.locator("input[name$=delivery_hours]").fill("7")
    answers = iter([False, True])
    page.on("dialog", lambda asked: asked.accept() if next(answers) else asked.dismiss())
    window.locator("[data-supply-close]").click()
    expect(window).to_be_visible()
    with page.expect_navigation():
        window.locator("[data-supply-close]").click()
    expect(page.locator(".plan-supply__links li")).to_be_visible()
    expect(page.locator(".plan-supply__links li")).to_contain_text("only")


@pytest.mark.parametrize("half_written", [False, True])
def test_the_order_and_the_link_are_changed_from_the_form_itself(
    open_panel: Callable[..., Page],
    suppliers: Suppliers,  # noqa: F811
    plan: Plan,  # noqa: F811
    half_written: bool,
):
    _two(suppliers, plan)
    page = open_panel(reverse("admin:catalog_plan_change", args=[plan.pk]))
    if half_written:
        page.locator("#id_title").fill("نام نیمه‌کاره")
    rows = page.locator(".plan-supply__links li")

    page.get_by_role("button", name=re.compile("بردن second به یک پله بالاتر")).click()
    expect(rows.first).to_contain_text("second")
    assert _order(plan) == ["second", "first"]
    if half_written:
        page.keyboard.press("Escape")
        expect(page.locator("#supply-window")).to_be_hidden()

    page.get_by_role("button", name=re.compile(r"حذف اتصال.*second")).click()
    expect(rows).to_have_count(1)
    assert _order(plan) == ["first"]
    assert not page.locator(".errornote").count()
    if half_written:
        expect(page.locator("#id_title")).to_have_value("نام نیمه‌کاره")


def test_who_may_not_see_suppliers_gets_no_window(client: Any, plan: Plan):  # noqa: F811
    from django.contrib.auth.models import Permission

    from apps.accounts.models import User

    helper = User.objects.create_user("helper@example.test", "x", is_staff=True)
    helper.user_permissions.set(
        Permission.objects.filter(codename__in=["view_product", "change_product", "change_plan"])
    )
    client.force_login(helper)
    form = client.get(reverse("admin:catalog_product_change", args=[plan.product_id]))
    assert form.status_code == 200 and "supply-window" not in form.content.decode()
    url = reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])
    assert client.get(url, headers={"X-Panel-Fragment": "1"}).status_code in {302, 403}


@pytest.mark.parametrize("width", [390, 1440])
def test_a_page_to_buy_from_is_added_and_kept_over_the_form(
    open_panel: Callable[..., Page], suppliers: Suppliers, plan: Plan, width: int  # noqa: F811
):
    _link(plan, suppliers.says("bot", 6, 0))
    plan.refresh_from_db()
    assert plan.supplier_stock == 0
    page = open_panel(reverse("admin:catalog_product_change", args=[plan.product_id]), width=width)
    page.locator(".plan-supply").get_by_role("link", name="افزودن با لینک").click()
    window = page.locator("#supply-window")
    new = window.locator("#plan-hand")
    expect(new).to_be_in_viewport()
    _shot(page, f"hand-new-{width}")
    new.get_by_label("لینک صفحه‌ی خرید").fill("https://market.example/itm/some-offer/6298")
    new.get_by_label("قیمت خرید هر عدد").fill("شش")
    new.get_by_role("button", name="افزودن تأمین‌کننده").click()
    expect(new.locator(".supply-field-error")).to_contain_text("قیمت را فقط با عدد بنویسید")
    new.get_by_label("قیمت خرید هر عدد").fill("۶٫۵")
    new.get_by_role("button", name="افزودن تأمین‌کننده").click()
    expect(window.locator("[data-supply-messages]")).to_contain_text("اضافه شد")

    card = window.locator(".plan-supplier").nth(1)
    expect(card).to_contain_text("market.example")
    expect(card).to_contain_text("تأمین‌کننده‌ی فعلی")
    assert page.evaluate(OVERFLOW) <= 0
    _shot(page, f"hand-card-{width}")
    plan.refresh_from_db()
    assert plan.is_in_stock and int(plan.cost_price) == 1_885_000

    card.get_by_label("الان موجود است").uncheck()
    card.get_by_role("button", name=re.compile("ذخیره‌ی قیمت و موجودی")).click()
    expect(window.locator("[data-supply-messages]")).to_contain_text("ذخیره شد")
    plan.refresh_from_db()
    assert not plan.is_in_stock


def test_the_cheapest_is_chosen_in_the_window(
    open_panel: Callable[..., Page], suppliers: Suppliers, plan: Plan  # noqa: F811
):
    _link(plan, suppliers.says("dear", 9, 5), suppliers.says("cheap", 6, 5))
    page = open_panel(reverse("admin:catalog_plan_change", args=[plan.pk]))
    expect(page.locator(".plan-supply__step")).to_have_count(2)
    page.locator(".plan-supply").get_by_role("link", name="تأمین و سود پلن").click()
    window = page.locator("#supply-window")
    _shot(page, "order")
    window.get_by_role("button", name="خرید از ارزان‌ترین").click()
    expect(window.locator("[data-supply-messages]")).to_contain_text("از ارزان‌ترین")
    plan.refresh_from_db()
    assert plan.buys_cheapest and int(plan.cost_price) == 1_740_000
    _shot(page, "order-cheapest")
    expect(window.get_by_role("button", name=re.compile("به‌عنوان اصلی"))).to_have_count(0)
    window.get_by_role("button", name="خرید به ترتیب فهرست").click()
    expect(window.locator("[data-supply-messages]")).to_contain_text("به ترتیب همین فهرست")
    plan.refresh_from_db()
    assert not plan.buys_cheapest and int(plan.cost_price) == 2_610_000


def test_a_new_sign_in_elsewhere_and_a_lost_answer_lose_nothing(
    open_panel: Callable[..., Page],
    suppliers: Suppliers,  # noqa: F811
    plan: Plan,  # noqa: F811
    live_server: Any,
):
    _two(suppliers, plan)
    page = open_panel(reverse("admin:catalog_product_change", args=[plan.product_id]))
    page.locator(".plan-supply").get_by_role("link", name="افزودن با لینک").click()
    window = page.locator("#supply-window")
    url = window.locator("#plan-hand").get_by_label("لینک صفحه‌ی خرید")
    url.fill("https://market.example/x")
    window.locator("#plan-hand").get_by_label("قیمت خرید هر عدد").fill("6")

    page.on("dialog", lambda asked: asked.dismiss())
    for _time in range(4):
        page.keyboard.press("Escape")
    expect(window).to_be_visible()
    expect(url).to_have_value("https://market.example/x")

    owner = User.objects.get(is_superuser=True)
    Session.objects.all().delete()
    add = window.get_by_role("button", name="افزودن تأمین‌کننده")
    add.click()
    expect(window.locator("[data-supply-messages]")).to_contain_text("شاید ورودتان به پنل تمام شده")
    again = Client()
    again.force_login(owner, backend=PASSWORD_BACKEND)
    page.context.clear_cookies()
    page.context.add_cookies(browser_cookies(again, live_server.url))
    other = page.context.new_page()
    other.goto(page.url)
    other.close()
    add.click()
    expect(window.locator("[data-supply-messages]")).to_contain_text("اضافه شد")

    # The form's own buttons are sent from here too, with what is half written still in it.
    page.keyboard.press("Escape")
    expect(window).to_be_hidden()
    expect(page.locator(".plan-supply__links li")).to_have_count(3)

    # Closed before the answer: the form still shows what was done.
    page.locator(".plan-supply").get_by_role("link", name="تأمین و سود پلن").first.click()
    expect(window.locator(".plan-supplier")).to_have_count(3)
    held: list[Any] = []
    page.route("**/remove/", lambda route: held.append(route))
    window.locator(".plan-supplier .link-card__remove").first.click()
    page.keyboard.press("Escape")
    expect(window).to_be_hidden()
    held[0].continue_()
    expect(page.locator(".plan-supply__links li")).to_have_count(2)


def test_the_forms_own_buttons_outlive_a_new_sign_in_and_a_lost_connection(
    open_panel: Callable[..., Page],
    suppliers: Suppliers,  # noqa: F811
    plan: Plan,  # noqa: F811
    live_server: Any,
):
    _two(suppliers, plan)
    page = open_panel(reverse("admin:catalog_product_change", args=[plan.product_id]))
    name = page.locator("#id_name")
    name.fill("half written")
    owner = User.objects.get(is_superuser=True)
    Session.objects.all().delete()
    again = Client()
    again.force_login(owner, backend=PASSWORD_BACKEND)
    page.context.clear_cookies()
    page.context.add_cookies(browser_cookies(again, live_server.url))
    box = page.locator(".plan-supply").first
    box.locator("button[formaction*='/primary/']").first.click()
    window = page.locator("#supply-window")
    expect(window.locator(".plan-supplier").first).to_contain_text("second")
    page.keyboard.press("Escape")
    expect(window).to_be_hidden()
    expect(name).to_have_value("half written")

    # Done on the server, and the connection went before it could say so.
    page.once("dialog", lambda asked: asked.accept())
    page.reload()

    def lost(route: Any) -> None:
        route.fetch()
        route.abort()

    page.route("**/remove/", lost)
    page.locator(".plan-supply").get_by_role("link", name="تأمین و سود پلن").first.click()
    window.locator(".plan-supplier .link-card__remove").first.click()
    expect(window.locator("[data-supply-messages]")).to_contain_text("ارتباط برقرار نشد")
    page.keyboard.press("Escape")
    expect(page.locator(".plan-supply__links li")).to_have_count(1)
