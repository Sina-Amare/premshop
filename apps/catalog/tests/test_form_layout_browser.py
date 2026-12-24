"""The panel's forms as a browser lays them out: boxes that keep to their place, sections a
screen reader can tell apart, and messages that stand where the operator is looking."""

from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal
from itertools import combinations
from urllib.parse import urlencode

import pytest
from django.urls import reverse
from playwright.sync_api import Page, expect

from apps.catalog.models import Plan, Product
from apps.catalog.tests.test_admin_browser import (  # noqa: F401
    change_form,
    open_panel,
    product,
    with_sections_and_a_question,
)
from apps.catalog.tests.test_plan_matching import make_offer
from apps.core.panel_links import RETURN_PARAM

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

Open = Callable[..., Page]

BOXES = """selector => [...document.querySelectorAll(selector)].map(e => {
    const box = e.getBoundingClientRect();
    const holder = (e.closest(".row-card") || document.documentElement).getBoundingClientRect();
    return {
        id: e.id, left: box.left, right: box.right, top: box.top, bottom: box.bottom,
        inside: box.left >= holder.left - 1 && box.right <= holder.right + 1 &&
            box.left >= 0 && box.right <= innerWidth,
    };
})"""
IN_VIEW = """e => {
    const box = e.getBoundingClientRect();
    return box.height > 0 && box.top >= 0 && box.bottom <= innerHeight;
}"""


def plan_form(product: Product) -> str:  # noqa: F811
    return reverse("admin:catalog_plan_change", args=[product.plans.get().pk])


def meet(one: dict[str, float], other: dict[str, float]) -> bool:
    return (
        one["left"] < other["right"]
        and other["left"] < one["right"]
        and one["top"] < other["bottom"]
        and other["top"] < one["bottom"]
    )


@pytest.mark.parametrize("width", [1440, 1366, 1100, 1024, 390, 320])
@pytest.mark.parametrize("address", [change_form, plan_form])
def test_the_boxes_of_a_discount_stand_apart(
    open_panel: Open, product: Product, address: Callable[..., str], width: int  # noqa: F811
):
    """A date was drawn over the time beside it, and one of them could not be pressed."""
    page = open_panel(address(product), width)
    page.evaluate("document.querySelectorAll('details').forEach(part => part.open = true)")
    prefix = "id_plans-0-" if address is change_form else "id_"
    names = ["promo_price"] + [
        f"promo_{edge}_at_{part}" for edge in ("starts", "ends") for part in (0, 1)
    ]

    boxes = page.evaluate(BOXES, ",".join(f"#{prefix}{name}" for name in names))

    assert len(boxes) == 5
    for one, other in combinations(boxes, 2):
        assert not meet(one, other), (one, other)
    assert all(box["inside"] for box in boxes), boxes
    # The buttons in them too: the day's calendar and the clock's list.
    openers = page.evaluate(BOXES, "[data-box-open]")
    assert all(box["inside"] for box in openers), openers
    assert page.evaluate("document.documentElement.scrollWidth") <= width


def test_a_typed_day_brings_its_hour_and_keeps_the_one_that_is_there(
    open_panel: Open, product: Product  # noqa: F811
):
    """A discount «until the 29th» was refused for want of an hour."""
    page = open_panel(plan_form(product))
    for edge, hour in (("starts", "00:00"), ("ends", "23:59")):
        day, clock = (page.locator(f"#id_promo_{edge}_at_{part}") for part in (0, 1))
        day.fill("1405/12/29")
        day.press("Tab")
        expect(clock).to_have_value(hour)

        clock.click()
        page.keyboard.type("18:30")
        day.fill("1406/01/05")
        day.press("Tab")
        expect(clock).to_have_value("18:30")

        clock.fill("")
        day.press("Tab")
        day.fill("1405/12/29")
        day.press("Tab")
        expect(clock).to_have_value(hour)
        day.fill("")
        day.press("Tab")
        expect(clock).to_have_value("")


@pytest.mark.parametrize(
    "path",
    [
        change_form,
        plan_form,
        lambda _: "/admin/catalog/banner/add/",
        lambda _: "/admin/orders/discountcode/add/",
    ],
    ids=["product", "plan", "banner", "discount"],
)
def test_each_section_is_named_by_its_own_heading(
    open_panel: Open, product: Product, path: Callable[..., str]  # noqa: F811
):
    """Two sections shared one id, so a screen reader named both after the first."""
    page = open_panel(path(product))

    found = page.evaluate("""() => {
            const ids = [...document.querySelectorAll("[id]")].map(e => e.id);
            return {
                twice: ids.filter((id, at) => id && ids.indexOf(id) !== at),
                lost: [...document.querySelectorAll("fieldset[aria-labelledby]")]
                    .filter(e => !e.contains(document.getElementById(e.getAttribute("aria-labelledby"))))
                    .map(e => e.getAttribute("aria-labelledby")),
                named: document.querySelectorAll("fieldset[aria-labelledby]").length,
            };
        }""")

    assert found["named"] > 1, "positive control: the sections carry a name"
    assert found["twice"] == []
    assert found["lost"] == []


@pytest.mark.parametrize("width", [1440, 390])
def test_the_saved_message_is_at_the_offer_the_operator_returns_to(
    open_panel: Open, product: Product, width: int  # noqa: F811
):
    """It was at the top of the list, sixteen hundred pixels above the row on the screen."""
    offers = [make_offer(f"GPT {number}", available=5) for number in range(30)]
    back = f"/admin/catalog/product/suppliers/offers/#offer-{offers[20].pk}"
    page = open_panel(f"{change_form(product)}?{urlencode({RETURN_PARAM: back})}", width)

    page.locator('[name="_save"]').click()

    page.wait_for_url(f"**{back}")
    said = page.locator(f"#offer-{offers[20].pk}").get_by_role("status")
    expect(said).to_contain_text("ذخیره شد")
    page.wait_for_function(
        f"({IN_VIEW})(document.querySelector('#offer-{offers[20].pk} [data-panel-notice]'))"
    )


@pytest.mark.parametrize("width", [1440, 390])
def test_saving_and_staying_opens_at_the_plan_that_was_edited(
    open_panel: Open, product: Product, width: int  # noqa: F811
):
    for days in (90, 180):
        Plan.objects.create(
            product=product,
            title=f"{days} روزه",
            duration_days=days,
            cost_price=Decimal("900000"),
            sale_price=Decimal("1450000"),
            input_type="none",
            telegram_required=False,
            sort_order=days,
        )
    page = open_panel(change_form(product), width)
    page.locator("#id_plans-1-sale_price").fill("1500000")

    page.locator('[name="_continue"]').click()

    card = page.locator(".form-group", has=page.locator("#id_plans-1-sale_price"))
    expect(card.get_by_role("status")).to_contain_text("ذخیره شد")
    page.wait_for_function(
        f"({IN_VIEW})(document.querySelector('.form-group [data-panel-notice]'))"
    )
    assert card.locator("h3").evaluate(IN_VIEW)
    assert page.evaluate("window.scrollY") > 300
    assert product.plans.get(duration_days=90).sale_price == Decimal("1500000")


def test_a_refused_save_stays_at_the_top_and_leads_to_each_field(
    open_panel: Open, product: Product  # noqa: F811
):
    page = open_panel(plan_form(product), 390)
    page.locator("#id_title").fill("")
    page.locator("#id_sale_price").fill("0")

    page.locator('[name="_continue"]').click()

    note = page.locator(".errornote")
    expect(note).to_be_visible()
    assert note.evaluate(IN_VIEW)
    links = note.locator(".form-refusals a")
    expect(links).to_have_count(2)
    links.nth(1).click()
    expect(page.locator("#id_sale_price")).to_be_focused()
    assert page.locator("#id_sale_price").evaluate(IN_VIEW)


@pytest.mark.parametrize("width", [1440, 320])
def test_a_row_to_be_deleted_says_which_and_leaves_the_save_bar_free(
    open_panel: Open, product: Product, width: int  # noqa: F811
):
    """The sheet over the row lay over the save bar too, and did not say what it covered."""
    with_sections_and_a_question(product)
    page = open_panel(change_form(product), width)
    row = page.locator("#questions-group .form-group").first
    sheet = row.locator(".row-undo")
    expect(sheet).to_be_hidden()
    box = row.locator(".row-delete input")
    expect(box).to_have_accessible_name("حذف، روی کدام ایمیل فعال می‌شه؟")
    row.locator(".row-delete").click()

    expect(sheet).to_contain_text("روی کدام ایمیل فعال می‌شه؟")
    # The sheet reaches under the bar at the foot of the window, and the bar is what is pressed.
    page.evaluate(
        "e => scrollBy(0, e.getBoundingClientRect().bottom - innerHeight + 20)",
        sheet.element_handle(),
    )
    assert page.locator('[name="_save"]').evaluate("""e => {
            const box = e.getBoundingClientRect();
            return e.contains(document.elementFromPoint(
                box.left + box.width / 2, box.top + box.height / 2));
        }""")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    box.focus()
    page.keyboard.press("Space")

    expect(sheet).to_be_hidden()


def test_a_new_row_is_deleted_where_the_others_are(
    open_panel: Open, product: Product  # noqa: F811
):
    with_sections_and_a_question(product)
    page = open_panel(change_form(product))
    page.locator("#sections-group .add-row").click()

    ends = page.locator("#sections-group .row-delete:visible").evaluate_all(
        "all => all.map(e => Math.round(e.getBoundingClientRect().left))"
    )
    assert len(ends) == 3 and len(set(ends)) == 1, ends


def test_a_file_box_names_its_file_and_opens_it(open_panel: Open, product: Product):  # noqa: F811
    """Three kinds of box did one job, and none said which file was there."""
    page = open_panel("/admin/catalog/banner/add/")
    expect(page.locator(".file-box__name").first).to_have_value("فایلی انتخاب نشده")
    expect(page.get_by_role("link", name="مشاهده‌ی فایل")).to_have_count(0)

    product.image = "products/claude-pro.svg"
    product.save()
    page = open_panel(change_form(product))
    box = page.locator(".file-box:has(#id_image)")
    name = box.locator(".file-box__name")
    expect(name).to_have_value("claude-pro.svg")
    see = box.get_by_role("link", name=re.compile("مشاهده‌ی فایل.*claude-pro.svg"))
    expect(see).to_have_attribute("href", product.image.url)
    chosen = {"name": "new.svg", "mimeType": "image/svg+xml", "buffer": b"<svg/>"}
    page.locator("#id_image").set_input_files(chosen)
    expect(name).to_have_value("new.svg")


@pytest.mark.parametrize("width", [1280, 1440])
def test_the_way_to_the_preview_is_on_every_field_and_covers_no_label(
    open_panel: Open, product: Product, width: int  # noqa: F811
):
    """Three boxes on one line left no room for it beside «حداکثر تعداد در هر سفارش»."""
    page = open_panel(change_form(product), width=width)
    seen = page.evaluate("""() => {
        document.querySelectorAll("#product_form details").forEach(e => { e.open = true; });
        const seen = { ways: 0, gone: [], over: [] };
        for (const way of document.querySelectorAll(".field-line > .field-preview")) {
            if (way.closest(".field-row.hidden, .empty-form")) continue;
            const words = document.createRange();
            words.selectNodeContents(way.parentElement.querySelector("label"));
            const [a, b] = [way, words].map(e => e.getBoundingClientRect());
            seen.ways += 1;
            if (!a.width) seen.gone.push(way.dataset.snapshotField);
            else if (a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom)
                seen.over.push(way.dataset.snapshotField);
        }
        return seen;
    }""")
    assert seen["ways"] > 20, "positive control"
    assert (seen["gone"], seen["over"]) == ([], [])


def test_a_file_that_is_missing_is_marked_like_any_other_box(open_panel: Open):  # noqa: F811
    page = open_panel("/admin/catalog/banner/add/")
    page.evaluate("document.querySelector('[name=_save]').form.noValidate = true")
    page.locator('[name="_save"]').click()

    expect(page.locator(".errornote")).to_be_visible()
    borders = page.evaluate("""() => {
            const line = e => getComputedStyle(e).borderTopColor;
            return [
                line(document.querySelector("#id_target")),
                line(document.querySelector(".errors .file-box")),
            ];
        }""")

    assert borders[0] == borders[1]
