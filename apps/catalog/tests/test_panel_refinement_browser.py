import re
from pathlib import Path

import pytest
from django.conf import settings
from playwright.sync_api import expect

from apps.catalog.models import Category, Product
from apps.catalog.tests.test_admin_browser import (
    PHONE,
    change_form,
    save,
    with_sections_and_a_question,
)
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_admin_browser import product as product
from apps.core.tests.test_accessibility_browser import contrast

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


# A section has no surface of its own, so its messages are read on whatever lies under it.
# The canvas turns the page's oklch() into the rgb() that `contrast` reads.
SURFACE = """e => {
    let part = e;
    const colour = () => getComputedStyle(part).backgroundColor;
    while (part.parentElement && colour() === 'rgba(0, 0, 0, 0)') part = part.parentElement;
    const ctx = document.createElement('canvas').getContext('2d');
    ctx.fillStyle = 'white'; ctx.fillRect(0, 0, 1, 1);
    ctx.fillStyle = colour(); ctx.fillRect(0, 0, 1, 1);
    return `rgb(${[...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3).join(',')})`;
}"""


def test_composite_promotion_fields_have_one_way_to_the_preview(open_panel, product):
    """A date and its time are two boxes of one field."""
    plan = product.plans.first()
    page = open_panel(f"/admin/catalog/plan/{plan.pk}/change/", width=390)
    for name in ["promo_starts_at", "promo_ends_at"]:
        assert (
            page.locator(f"#id_{name}_0").evaluate(
                "e=>e.closest('.field-line').querySelectorAll('.field-preview').length"
            )
            == 1
        )


def test_a_section_says_once_where_its_values_are_used(open_panel, product):
    """The same sentence stood under each of a plan's seven fields."""
    page = open_panel(change_form(product))
    for section in page.locator(".form-section").all():
        notes = section.locator(".placement-note").all_text_contents()
        assert len(notes) == len(set(notes)), notes


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_brand_validation_message_meets_AA_in_both_themes(open_panel, product, theme):
    page = open_panel(change_form(product))
    page.evaluate("theme=>localStorage.setItem('adminTheme',JSON.stringify(theme))", theme)
    page.reload()
    page.locator("#id_brand_colour").fill("invalid")
    error = page.locator("[data-brand-error]")
    expect(error).to_be_visible()
    foreground = error.evaluate("e=>getComputedStyle(e).color")
    background = error.evaluate(SURFACE)
    assert contrast(foreground, background) >= 4.5


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_server_validation_message_meets_AA_in_both_themes(open_panel, product, theme):
    page = open_panel(change_form(product))
    page.evaluate("theme=>localStorage.setItem('adminTheme',JSON.stringify(theme))", theme)
    page.reload()
    page.locator("#id_name").fill("")
    save(page)
    error = page.locator(".errorlist").first
    expect(error).to_be_visible()
    foreground = error.evaluate("""e=>{
        const canvas=document.createElement('canvas'), ctx=canvas.getContext('2d');
        ctx.fillStyle=getComputedStyle(e).color;ctx.fillRect(0,0,1,1);
        return 'rgb('+[...ctx.getImageData(0,0,1,1).data].slice(0,3).join(',')+')';
    }""")
    background = error.evaluate(SURFACE)
    assert contrast(foreground, background) >= 4.5


@pytest.mark.parametrize("saved_image", [False, True])
def test_clearing_an_uploaded_image_restores_saved_art_or_monogram(
    open_panel, product, saved_image
):
    if saved_image:
        product.image = "products/preview-original.png"
        product.save()
    page = open_panel(change_form(product))
    pixels = (Path(settings.BASE_DIR) / "static/img/favicon-32.png").read_bytes()
    page.route(
        "**/media/products/preview-original.png",
        lambda route: route.fulfill(content_type="image/png", body=pixels),
    )
    if saved_image:
        page.reload()
    art = page.locator("[data-brand-preview] .pcard__art")
    original = art.locator("img").get_attribute("src") if saved_image else None
    image = page.locator("#id_image")
    image.set_input_files({"name": "new.png", "mimeType": "image/png", "buffer": pixels})
    expect(art.locator("img")).to_have_attribute("src", re.compile("^blob:"))
    image.set_input_files([])
    if saved_image:
        expect(art.locator("img")).to_have_attribute("src", original)
        page.locator('[name="image-clear"]').check()
        expect(art.locator("img")).to_have_count(0)
        expect(art.locator(".pcard__mono")).to_be_visible()
        page.locator('[name="image-clear"]').uncheck()
        expect(art.locator("img")).to_have_attribute("src", original)
    else:
        expect(art.locator("img")).to_have_count(0)
        expect(art.locator(".pcard__mono")).to_be_visible()


def test_a_stacked_rows_title_clears_its_drag_handle_on_a_phone(open_panel, product):
    with_sections_and_a_question(product)
    page = open_panel(change_form(product), width=390)
    for group in ("questions", "sections", "plans"):
        row = page.locator(f"#{group}-group .row-card").first
        handle = row.locator("[x-sort\\:handle]").bounding_box()
        title = row.locator(".row-card__name").bounding_box()
        # In RTL the handle is at the right, so the title must end where the handle begins.
        assert title["x"] + title["width"] <= handle["x"] + 0.5, group
        remove = row.locator(".row-delete").bounding_box()
        assert remove["x"] + remove["width"] <= title["x"] + 0.5, group


@pytest.mark.parametrize("width, floor", [(390, 44), (1440, 40)])
def test_the_neutral_colour_reset_is_a_button_with_room_to_tap(open_panel, product, width, floor):
    page = open_panel(change_form(product), width=width)
    reset = page.locator("[data-brand-reset]")
    box = reset.bounding_box()
    assert box["height"] >= floor
    expect(reset).to_have_css("border-top-width", "1px")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_the_bulk_action_bar_controls_are_44px_on_a_phone(open_panel, product):
    page = open_panel("/admin/catalog/product/", PHONE)
    page.check(f"input.action-select[value='{product.pk}']")
    # The run button appears once an action is chosen.
    page.select_option("#changelist-actions select[name=action]", "publish")

    for control in ("select[name=action]", "button[type=submit]"):
        field = page.locator(f"#changelist-actions-wrapper {control}").first
        expect(field).to_be_visible()
        assert field.bounding_box()["height"] >= 44, control


@pytest.mark.parametrize("path", ["/admin/catalog/product/", "/admin/catalog/plan/"])
def test_a_very_long_name_wraps_in_its_cell_instead_of_widening_the_list(open_panel, product, path):
    Product.objects.filter(pk=product.pk).update(name="Claude Pro Max Ultra " * 7)
    page = open_panel(path, 1440)
    cell = page.locator("#result_list tbody th").first
    # Unwrapped, 147 characters run past 1,000px.
    assert cell.bounding_box()["width"] <= 480
    assert page.evaluate(
        "(() => { const w = document.querySelector('#changelist .overflow-x-auto'); return w.scrollWidth <= w.clientWidth + 1; })()"
    )


def test_the_category_cards_on_a_phone_keep_drag_and_tick_on_one_row(open_panel, product):
    # One category alone has no order to change, so its row has no handle.
    Category.objects.create(name="موسیقی", slug="music", sort_order=2)
    page = open_panel("/admin/catalog/category/", PHONE)
    middles = page.locator("#result_list tbody tr").first.evaluate(
        """row => [...row.children].filter(c => !c.dataset.label).map(c => {
            const box = c.getBoundingClientRect();
            return Math.round(box.top + box.height / 2);
        })"""
    )
    assert len(middles) >= 2 and max(middles) - min(middles) <= 2, middles


def test_a_switchs_help_sits_under_it_and_its_name_beside_it(open_panel, product):
    plan = product.plans.first()
    page = open_panel(f"/admin/catalog/plan/{plan.pk}/change/", 1440)
    switch = page.locator("#id_is_available").bounding_box()
    name = page.locator("label[for=id_is_available]").last.bounding_box()
    help_text = page.locator("#id_is_available_helptext").bounding_box()

    middle = switch["y"] + switch["height"] / 2
    assert name["y"] <= middle <= name["y"] + name["height"], "one line"
    assert help_text["y"] >= switch["y"] + switch["height"] - 1, (help_text, switch)
