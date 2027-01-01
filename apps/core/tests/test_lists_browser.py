"""The lists of the panel under a hand: ticking, filtering, paging and ordering.

Every list is one page (templates/admin/change_list.html) with one stylesheet and one script, so
what is checked here on the catalogue, the accounts and the payments holds for the others.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, expect

from apps.accounts.models import User
from apps.catalog.models import Category, Plan, Product
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.core.models import MailAttempt

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

DESKTOP, TABLET, PHONE = 1440, 820, 390
PRODUCTS, PLANS = "/admin/catalog/product/", "/admin/catalog/plan/"
CATEGORIES, USERS = "/admin/catalog/category/", "/admin/accounts/user/"
Open = Callable[..., Page]


@pytest.fixture
def shop() -> None:
    """Four categories, four products with a plan each, and four customers."""
    for number, name in enumerate(["هوش مصنوعی", "سرگرمی", "آموزش", "بازی"]):
        category = Category.objects.create(name=name, slug=f"group-{number}", sort_order=number)
        product = Product.objects.create(
            category=category, name=f"Product {number}", slug=f"product-{number}"
        )
        Plan.objects.create(product=product, title="۱ ماهه", cost_price=90, sale_price=145)
        User.objects.create_user(f"buyer{number}@example.test")


# --- Ticking ------------------------------------------------------------------------


@pytest.mark.parametrize("width", [DESKTOP, PHONE])
@pytest.mark.parametrize("path", [PRODUCTS, PLANS, CATEGORIES])
def test_the_count_of_ticked_rows_is_true_and_the_head_ticks_them_all(
    open_panel: Open, shop: None, path: str, width: int
):
    """The bar said «۰ از ۴» whatever was ticked, and the head's box ticked nothing."""
    page = open_panel(path, width)
    boxes = page.locator("#result_list input.action-select")
    assert boxes.count() == 4

    boxes.nth(0).check()
    boxes.nth(1).check()

    counter = page.locator(".action-counter")
    expect(counter).to_be_visible()
    expect(counter).to_contain_text("۲")
    expect(counter).to_contain_text("۴")

    # On a phone the head of the table is one written label, with the same box in it.
    whole = page.locator(".list-select-all")
    if width == PHONE:
        expect(whole).to_have_text("انتخاب همه‌ی این صفحه")
        box = whole.bounding_box()
        assert box and box["height"] >= 44, box
        whole.click()
    else:
        page.locator("#action-toggle").check()
    assert page.locator("#result_list input.action-select:checked").count() == 4
    page.locator("#action-toggle").uncheck()
    assert page.locator("#result_list input.action-select:checked").count() == 0


@pytest.mark.parametrize("width", [DESKTOP, TABLET, PHONE])
@pytest.mark.parametrize("path", [PRODUCTS, CATEGORIES, USERS])
def test_a_press_beside_the_tick_ticks_and_never_opens_the_row(
    open_panel: Open, shop: None, path: str, width: int
):
    """The box is 16px and the link of the row covered everything around it."""
    page = open_panel(path, width)
    box = page.locator("#result_list input.action-select").first
    under = box.evaluate("""e => {
            const b = e.getBoundingClientRect(), x = b.x + b.width / 2, y = b.y + b.height / 2;
            return [[14, 0], [-14, 0], [0, 14], [0, -14], [20, 0], [0, 20]].map(
                ([dx, dy]) => document.elementFromPoint(x + dx, y + dy) === e
            );
        }""")
    assert under == [True] * 6
    shown = box.bounding_box()
    assert shown
    before = page.url

    page.mouse.click(shown["x"] + shown["width"] / 2 + 14, shown["y"] + shown["height"] / 2)

    assert box.is_checked() and page.url == before


@pytest.mark.parametrize("width", [DESKTOP, PHONE])
@pytest.mark.parametrize("path", [PRODUCTS, USERS])
def test_the_last_row_is_read_above_the_bar_of_the_ticked_rows(
    open_panel: Open, shop: None, path: str, width: int
):
    """The page keeps as much room at its end as the bar takes, on a phone too."""
    page = open_panel(path, width, 420)
    page.locator(".list-select-all").click()
    bar = page.locator(".bulk-bar")
    expect(bar).to_be_visible()

    page.evaluate("scrollTo(0, document.documentElement.scrollHeight)")

    last = page.locator("#result_list tbody tr").last.bounding_box()
    over = bar.bounding_box()
    assert last and over and last["y"] + last["height"] <= over["y"], (last, over)
    assert over["y"] + over["height"] <= 420 and over["x"] >= 0
    assert over["x"] + over["width"] <= width


# --- Filtering ----------------------------------------------------------------------


def test_a_filter_applies_as_it_is_chosen_and_stands_under_the_bar(open_panel: Open, shop: None):
    page = open_panel(PRODUCTS)
    Product.objects.filter(slug="product-0").update(status=Product.Status.ACTIVE)

    with page.expect_navigation():
        page.select_option("select[name=status__exact]", "draft", no_wait_after=True)

    assert parse_qs(urlsplit(page.url).query) == {"status__exact": ["draft"]}
    expect(page.locator(".list-count")).to_have_text("۳ از ۴ محصول")
    chip = page.locator(".panel-chip")
    expect(chip).to_contain_text("وضعیت: پیش‌نویس")
    with page.expect_navigation():
        chip.click(no_wait_after=True)
    assert urlsplit(page.url).query == ""
    expect(page.locator(".list-count")).to_have_text("۴ محصول")


def test_the_keyboard_can_pass_the_choices_of_a_filter(open_panel: Open, shop: None):
    """An arrow key changes a closed select one choice at a time. The list waits for the end of
    the choosing, and the new page puts the keyboard back where it was."""
    page = open_panel(PRODUCTS)
    field = page.locator("select[name=status__exact]")
    field.focus()
    first = page.url
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")
    assert page.url == first, "the first choice did not take the page away"
    chosen = field.input_value()
    assert chosen

    with page.expect_navigation():
        page.keyboard.press("Enter")

    assert parse_qs(urlsplit(page.url).query) == {"status__exact": [chosen]}
    expect(page.locator("select[name=status__exact]")).to_be_focused()


@pytest.mark.parametrize("width", [DESKTOP, PHONE, 320])
def test_the_search_is_emptied_inside_its_own_box(open_panel: Open, shop: None, width: int):
    """The «×» stood alone above the box."""
    page = open_panel(f"{PRODUCTS}?q=Product+1", width)
    clear = page.get_by_role("button", name="پاک کردن جستجو", exact=True)
    expect(clear).to_be_visible()
    inner, outer = clear.bounding_box(), page.locator("#searchbar").bounding_box()
    assert inner and outer
    assert inner["x"] >= outer["x"] and inner["y"] >= outer["y"] - 1
    assert inner["x"] + inner["width"] <= outer["x"] + outer["width"]
    assert inner["y"] + inner["height"] <= outer["y"] + outer["height"] + 1
    assert inner["width"] >= 44 and inner["height"] >= 44
    expect(page.locator(".list-tools__box kbd")).to_be_hidden()

    with page.expect_navigation():
        clear.click(no_wait_after=True)

    assert urlsplit(page.url).query == ""
    assert page.locator("#result_list tbody tr").count() == 4


def test_a_phone_sorts_from_the_bar_where_the_heads_are_not_shown(open_panel: Open, shop: None):
    page = open_panel(PRODUCTS, PHONE)
    assert page.locator("#result_list thead .panel-sort").first.is_hidden()
    names = page.locator("#result_list tbody th a[href*='/change/']")
    down = page.locator("select[name=o] option", has_text="محصول، نزولی").get_attribute("value")
    assert down
    page.locator("[data-list-fold]").click()

    with page.expect_navigation():
        page.select_option("select[name=o]", down, no_wait_after=True)

    assert re.findall(r"Product \d", " ".join(names.all_inner_texts()))[:2] == [
        "Product 3",
        "Product 2",
    ]
    assert open_panel(PRODUCTS).locator("select[name=o]").is_hidden(), "the heads are there"


@pytest.mark.parametrize("width", [PHONE, 320])
def test_a_phone_shows_the_rows_first_and_the_filters_when_asked(
    open_panel: Open, shop: None, width: int
):
    """Search, four selects and a disclosure stood between the heading and the first product."""
    page = open_panel(f"{PRODUCTS}?status__exact=draft", width)
    fold = page.locator("[data-list-fold]")
    status = page.locator("select[name=status__exact]")
    more = page.locator(".list-tools__more")
    row = page.locator("#result_list tbody tr").first.bounding_box()

    assert row and row["y"] + 100 < page.evaluate("innerHeight"), row
    expect(fold).to_have_attribute("aria-expanded", "false")
    expect(fold).to_contain_text("فیلتر و مرتب‌سازی")
    expect(status).to_be_hidden()
    expect(page.get_by_role("link", name=re.compile("پیش‌نویس")).first).to_be_visible()

    fold.click()

    expect(fold).to_have_attribute("aria-expanded", "true")
    expect(status).to_be_visible()
    expect(page.locator("select[name=o]")).to_be_visible()
    if more.count():
        expect(more.locator("select").first).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    fold.click()
    expect(status).to_be_hidden()


def test_a_wide_screen_has_its_filters_open_and_no_fold(open_panel: Open, shop: None):
    page = open_panel(PRODUCTS)
    expect(page.locator("[data-list-fold]")).to_be_hidden()
    expect(page.locator("select[name=status__exact]")).to_be_visible()


def test_without_a_script_the_filters_of_a_phone_are_open(open_panel: Open, shop: None):
    page = open_panel(PRODUCTS, PHONE)
    context = page.context.browser.new_context(
        java_script_enabled=False,
        viewport={"width": PHONE, "height": 844},
        storage_state=page.context.storage_state(),
    )
    try:
        plain = context.new_page()
        plain.goto(page.url)
        expect(plain.locator("[data-list-fold]")).to_be_hidden()
        expect(plain.locator("select[name=status__exact]")).to_be_visible()
        expect(plain.locator("select[name=o]")).to_be_visible()
    finally:
        context.close()


# --- Pages --------------------------------------------------------------------------


@pytest.mark.parametrize("width", [DESKTOP, PHONE, 320])
def test_a_page_number_is_a_target_of_44_pixels(open_panel: Open, width: int):
    MailAttempt.objects.bulk_create(
        MailAttempt(template="otp_code", recipient_hash="0" * 64, status="accepted")
        for _ in range(451)
    )
    page = open_panel("/admin/core/mailattempt/?p=4", width)

    sizes = page.locator(".list-pages a, .list-pages [aria-current]").evaluate_all(
        "all => all.map(e => { const b = e.getBoundingClientRect(); return [b.width, b.height]; })"
    )
    assert len(sizes) >= 7, "positive control: numbers on both sides, and the two steps"
    assert min(min(size) for size in sizes) >= 44, sizes
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


# --- Order --------------------------------------------------------------------------


@pytest.mark.parametrize("width", [DESKTOP, PHONE])
def test_a_new_order_says_it_is_not_saved_and_the_keyboard_can_make_one(
    open_panel: Open, shop: None, width: int
):
    page = open_panel(CATEGORIES, width)
    bar = page.locator("[data-order-bar]")
    warning = bar.get_by_text("ترتیب عوض شده و هنوز ذخیره نشده است.")
    expect(warning).to_be_hidden()

    page.locator("[data-move-row]").nth(2).focus()
    page.keyboard.press("ArrowUp")
    page.keyboard.press("ArrowUp")

    expect(warning).to_be_visible()
    expect(page.locator("[data-row-place]")).to_have_text("ردیف ۱ از ۴")
    expect(page.locator("[data-move-row]").nth(0)).to_be_focused()
    place = bar.bounding_box()
    assert place and place["y"] + place["height"] <= 900, "the save is in reach"
    expect(bar.get_by_role("link", name="انصراف")).to_be_visible()
    save = bar.get_by_role("button", name="ذخیره").bounding_box()
    assert save and save["height"] >= 44

    with page.expect_navigation():
        bar.get_by_role("button", name="ذخیره").click(no_wait_after=True)
    assert list(Category.objects.values_list("slug", flat=True)) == [
        "group-2",
        "group-0",
        "group-1",
        "group-3",
    ]


# --- Widths -------------------------------------------------------------------------


@pytest.mark.parametrize("width", [320, 390, 640, 767, 768, 900, 911, 912, 1023, 1024, 1280])
def test_no_list_is_wider_than_its_page_and_every_row_is_whole(
    open_panel: Open, shop: None, width: int
):
    """Between a phone and a desktop the categories and the banners fell apart: heads over cells
    of other columns, and rows cut at the frame."""
    page = open_panel(CATEGORIES, width)
    for path in (CATEGORIES, PRODUCTS, PLANS, USERS):
        page.goto(urlsplit(page.url)._replace(path=path, query="").geturl())
        seen = page.evaluate("""() => {
                const table = document.querySelector('#result_list'), frame = table.parentElement;
                const f = frame.getBoundingClientRect();
                const cells = [...table.querySelectorAll('tbody :is(td, th)')].filter(
                    e => e.getClientRects().length && getComputedStyle(e).position !== 'absolute'
                );
                return {
                    page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                    frame: frame.scrollWidth - frame.clientWidth,
                    cut: cells.filter(e => {
                        const b = e.getBoundingClientRect();
                        return b.left < f.left - 1 || b.right > f.right + 1;
                    }).length,
                    cells: cells.length,
                };
            }""")
        assert seen["cells"] >= 8, (path, seen)
        # Less than nothing is the room kept for the scroll bar.
        assert seen["page"] <= 0 and (seen["frame"], seen["cut"]) == (0, 0), (path, seen)


@pytest.mark.parametrize("width", [912, 1024, 1280, 1366, 1440])
def test_a_long_name_keeps_its_row_as_tall_as_the_next_one(
    open_panel: Open, shop: None, width: int
):
    """The columns were laid out for the window and not for the room beside the open menu, and a
    long name broke over three lines."""
    Product.objects.filter(slug="product-1").update(
        name="Claude Pro Max Ultra " * 7, slug="claude-pro-max-ultra-" * 7
    )
    page = open_panel(PRODUCTS, width)
    for path in (PRODUCTS, PLANS):
        page.goto(urlsplit(page.url)._replace(path=path).geturl())
        tall = page.locator("#result_list tbody tr").evaluate_all(
            "all => all.map(e => e.getBoundingClientRect().height)"
        )
        assert len(tall) == 4 and max(tall) - min(tall) <= 1, (path, tall)
        frame = page.locator(".list-frame").first
        assert frame.evaluate("e => e.scrollWidth <= e.clientWidth"), path


def test_a_picture_that_is_missing_leaves_the_letter_of_the_name(open_panel: Open, shop: None):
    """Its white square was the brightest thing of the dark list."""
    Product.objects.filter(slug="product-1").update(image="products/none.svg")
    page = open_panel(PRODUCTS)
    mark = page.locator("#result_list .row-mark:has(img)")

    mark.locator("img").evaluate("img => img.complete || new Promise(r => img.onerror = r)")

    assert mark.locator("img").evaluate("img => img.getBoundingClientRect().width") == 0
    assert mark.evaluate("e => getComputedStyle(e, '::before').content") == '"P"'


def test_the_way_to_what_is_missing_opens_it_with_the_guide_in_view(open_panel: Open, shop: None):
    """At the form's top the click seemed to do nothing; the guide beside the field says why."""
    page = open_panel(PRODUCTS)
    page.locator("#result_list .field-missing a").first.click()

    expect(page.locator(":target")).to_be_in_viewport()
    expect(page.locator("#form-guide h2")).to_be_in_viewport()
    expect(page.locator("#form-guide .form-guide__gaps a").first).to_be_in_viewport()
