"""The catalogue's lists and forms as a person meets them: with a thumb, on a phone.

What is checked here only exists in a browser: a step that opens the part of the form it
names and puts the keyboard there, a save bar that is always in reach, and rows that stay
short enough to read down.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from urllib.parse import urlencode

import pytest
from django.urls import reverse
from playwright.sync_api import Page, expect

from apps.catalog.models import Category, Plan, Product
from apps.catalog.tests.test_admin_browser import (  # noqa: F401
    change_form,
    open_panel,
    product,
    save,
)
from apps.core.panel_links import RETURN_PARAM

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

DESKTOP, PHONE, SMALL = 1440, 390, 320
Open = Callable[..., Page]

ON_SCREEN = """e => {
    const box = e.getBoundingClientRect();
    const bar = document.querySelector(".save-bar").getBoundingClientRect();
    return box.top >= 0 && box.bottom <= bar.top;
}"""


@pytest.mark.parametrize("width", [DESKTOP, PHONE])
def test_a_step_opens_the_part_it_names_and_puts_the_keyboard_there(
    open_panel: Open, product: Product, width: int  # noqa: F811
):
    Product.objects.filter(pk=product.pk).update(aliases="")
    page = open_panel(change_form(product), width)
    field = page.locator("#id_aliases")
    # The fold with nothing in it yet is open; closed by hand it has to open again.
    if field.is_visible():
        page.locator("details:has(#id_aliases) > summary").click()
    assert field.is_hidden(), "positive control: the field is folded away"

    page.locator('#form-guide a[href="#id_aliases"]').first.click()

    expect(field).to_be_focused()
    page.wait_for_function(f"({ON_SCREEN})(document.querySelector('#id_aliases'))")


def test_the_list_beside_the_form_marks_the_part_on_the_screen(
    open_panel: Open, product: Product  # noqa: F811
):
    page = open_panel(change_form(product), DESKTOP)
    marked = page.locator('.form-guide__name[aria-current="true"]')
    expect(marked).to_contain_text("مشخصات اصلی")
    # The middle of the form, then its end, where the last part cannot reach the top any more.
    page.locator("#id_warranty").evaluate("e => e.scrollIntoView({block: 'start'})")
    expect(marked).to_contain_text("تحویل و گارانتی")
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    expect(marked).to_contain_text("جستجو")
    page.evaluate("window.scrollTo(0, 0)")
    expect(marked).to_contain_text("مشخصات اصلی")


def test_the_step_that_was_pressed_is_the_one_that_is_marked(
    open_panel: Open, product: Product  # noqa: F811
):
    """Two steps share a part of the form, and the last parts cannot come up to the line that is
    read from: on a large screen three steps of eight marked another one."""
    page = open_panel(change_form(product), 1920, 1080)
    names = page.locator(".form-guide__name")
    marked = page.locator('.form-guide__name[aria-current="true"]')
    for index in range(names.count()):
        names.nth(index).click()
        page.wait_for_function("() => new Promise(done => requestAnimationFrame(() => done(true)))")
        assert marked.count() == 1
        assert marked.inner_text() == names.nth(index).inner_text()
    # Reading on from there, the list follows the page again.
    page.mouse.move(900, 500)
    page.mouse.wheel(0, -20_000)
    expect(marked).to_contain_text("مشخصات اصلی")


@pytest.mark.parametrize("width", [1440, PHONE])
def test_a_refused_save_starts_the_keyboard_at_the_reason_and_enter_saves(
    open_panel: Open, product: Product, width: int  # noqa: F811
):
    page = open_panel(change_form(product), width)
    name = page.locator("#id_name")
    typed = name.input_value()
    name.fill("")
    name.press("Enter")
    page.locator(".errornote").wait_for()
    # The steps name the field and lead to it, so the page starts there and not under them.
    title = page.locator("#form-guide-title")
    expect(title).to_be_focused()
    page.wait_for_function(f"({ON_SCREEN})(document.querySelector('.form-guide__gaps a'))")
    page.locator(".form-guide__gaps a", has_text="نام").first.press("Enter")
    expect(page.locator("#id_name")).to_be_focused()

    page.locator("#id_name").fill(typed)
    page.locator("#id_name").press("Enter")
    page.wait_for_url(lambda url: "/change/" not in url)
    assert "/add/" not in page.url


def test_an_address_with_a_field_opens_its_fold(open_panel: Open, product: Product):  # noqa: F811
    """The list's «۲ کمبود» and the supply pages link to a place on the form."""
    page = open_panel(f"{change_form(product)}#id_plans-0-promo_price")

    expect(page.locator("#id_plans-0-promo_price")).to_be_visible()


@pytest.mark.parametrize("width", [DESKTOP, PHONE, SMALL])
@pytest.mark.parametrize("model", ["product", "plan", "category"])
def test_saving_is_in_reach_from_the_first_screen(
    open_panel: Open, product: Product, width: int, model: str  # noqa: F811
):
    pk = {
        "product": product.pk,
        "plan": product.plans.get().pk,
        "category": product.category_id,
    }[model]
    page = open_panel(reverse(f"admin:catalog_{model}_change", args=[pk]), width, 844)

    for place in ("0", "document.body.scrollHeight / 2"):
        page.evaluate(f"window.scrollTo(0, {place})")
        button = page.locator(".save-bar button[name=_save]")
        box = button.bounding_box()
        assert box and box["y"] + box["height"] <= 844 and box["height"] >= 40, (place, box)
        assert button.evaluate(
            "e => { const b = e.getBoundingClientRect(); return document.elementFromPoint("
            "b.x + b.width / 2, b.y + b.height / 2) === e; }"
        ), "something lies over the button"
    # Deleting is on the page, and not beside saving.
    delete = page.locator(f"a[href*='/{model}/{pk}/delete/']")
    if delete.count():
        assert page.locator(".save-bar a[href*='/delete/']").count() == 0
    assert page.evaluate("document.documentElement.scrollWidth") <= width


def test_a_filtered_list_is_there_again_after_a_save_on_a_phone(
    open_panel: Open, product: Product, live_server  # noqa: F811
):
    page = open_panel("/admin/catalog/product/", PHONE)
    # A phone keeps the filters behind one press (apps/core/tests/test_lists_browser.py).
    page.locator("[data-list-fold]").click()
    # A select applies as it is chosen; the button is for the search.
    with page.expect_navigation():
        page.select_option("select[name=status__exact]", "draft", no_wait_after=True)
    listing = f"{live_server.url}/admin/catalog/product/?status__exact=draft"
    assert page.url == listing, "a select left on «همه» is not in the address"

    with page.expect_navigation():
        page.locator("#result_list th a", has_text="Claude Pro").click(no_wait_after=True)
    assert page.locator(".panel-back a").evaluate("e => e.href") == listing
    save(page, "_save")

    assert page.url == listing
    expect(page.get_by_text("Claude Pro").first).to_be_visible()


def test_the_way_back_is_the_first_thing_on_a_phone(
    open_panel: Open, product: Product, live_server  # noqa: F811
):
    back = reverse("admin:catalog_product_supplier_offers")
    page = open_panel(f"{change_form(product)}?{urlencode({RETURN_PARAM: back})}", PHONE)

    link = page.get_by_role("link", name="بازگشت به پیشنهادها").first
    box = page.locator(".panel-back a").bounding_box()
    assert box and box["y"] < 400 and box["height"] >= 44, box
    expect(link).to_be_visible()
    save(page, "_save")
    assert page.url == live_server.url + back


@pytest.mark.parametrize("path", ["/admin/catalog/product/", "/admin/catalog/plan/"])
def test_a_row_stays_short_on_a_phone(open_panel: Open, path: str):  # noqa: F811
    """Each cell on a line of its own made the plans 37,000px tall. A row is what fits
    beside its name, and still says its state, its price and its supplier."""
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    for number in range(6):
        made = Product.objects.create(
            category=category, name=f"Product {number}", slug=f"product-{number}"
        )
        Plan.objects.create(
            product=made, title="۱ ماهه", cost_price=Decimal(900000), sale_price=Decimal(1450000)
        )

    page = open_panel(path, PHONE)

    rows = page.locator("#result_list tbody tr")
    assert rows.count() == 6
    heights = rows.evaluate_all("rows => rows.map(row => row.getBoundingClientRect().height)")
    assert max(heights) <= 190, heights
    words = rows.first.inner_text()
    for said in ("Product 0", "product-0", "پیش‌نویس", "۱,۴۵۰,۰۰۰ تومان", "انتخاب تأمین‌کننده"):
        assert said in words, said


def test_a_price_is_readable_while_the_server_still_gets_plain_digits(
    open_panel: Open, product: Product  # noqa: F811
):
    page = open_panel(change_form(product), PHONE)
    field = page.locator("input[name=plans-0-sale_price]")

    field.fill("2750000")
    expect(page.locator("input[name=plans-0-sale_price] + .money-preview")).to_have_text(
        "۲,۷۵۰,۰۰۰ تومان"
    )
    assert field.input_value() == "2750000"
    save(page)

    assert product.plans.get().sale_price == 2750000


def test_a_folded_part_says_what_is_in_it(open_panel: Open, product: Product):  # noqa: F811
    """A closed part must not hide that a discount is running."""
    page = open_panel(change_form(product))
    promo = page.locator("details:has(#id_plans-0-promo_price) > summary")
    assert "بدون تخفیف" in promo.inner_text()

    product.plans.update(promo_price=Decimal("1190000"))
    page.reload()
    assert "۱,۱۹۰,۰۰۰ تومان" in promo.inner_text()


def test_every_target_of_the_guide_is_large_enough_for_a_thumb(
    open_panel: Open, product: Product  # noqa: F811
):
    page = open_panel(change_form(product), PHONE)

    small = page.locator("#form-guide a:visible, .save-bar button:visible").evaluate_all(
        "links => links.map(e => [e.innerText, e.getBoundingClientRect().height])"
        ".filter(([, height]) => height < 24)"
    )
    assert not small, small
