"""The hero's service showcase: a light logo grid from 761px that opens an in-row
product card on click, tap or keyboard activation, real links without scripts, and
a compact hero ending at its buttons on phones."""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from playwright.sync_api import expect

from apps.catalog.models import Category, Plan, Product
from apps.core.formatting import format_toman
from apps.core.tests.test_accessibility_browser import STYLED
from apps.core.tests.test_phone_layout_browser import DETECT

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

DEPARTMENTS = {
    "ai": (
        "هوش مصنوعی",
        "cobalt",
        "#10a37f",
        ["ChatGPT Plus", "Claude Pro", "Gemini Advanced", "Perplexity Pro"],
    ),
    "dev": (
        "برنامه‌نویسی",
        "graphite",
        "#2459d3",
        ["GitHub Copilot", "JetBrains All Products", "Cursor Pro", "Figma"],
    ),
    "media": (
        "سرگرمی",
        "berry",
        "#e11d48",
        ["Spotify Premium", "YouTube Premium", "Netflix", "Steam Wallet"],
    ),
    "gift": (
        "گیفت کارت",
        "forest",
        "#16a34a",
        ["Apple Gift Card", "Google Play Gift Card", "PlayStation", "Xbox"],
    ),
}

LONG_NAME = "Adobe Creative Cloud All Apps with Stock and Fonts"
LONG_NOTE = (
    "به‌علت محدودیت پرداخت بین‌المللی، تحویل این اشتراک ممکن است تا سه روز کاری"
    " پس از پرداخت طول بکشد."
)

SMALLEST_TEXT = """selector => Math.min(...[...document.querySelectorAll(selector + ' *')]
    .filter(e => [...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())
        && e.getClientRects().length && !e.closest('.sr-only'))
    .map(e => parseFloat(getComputedStyle(e).fontSize)))"""


@pytest.fixture
def catalog():
    """Sixteen services in four departments; the showcase takes the shelf's first twelve."""
    products = {}
    for order, (slug, (name, tone, brand, names)) in enumerate(DEPARTMENTS.items()):
        category = Category.objects.create(name=name, slug=slug, tone=tone, sort_order=order)
        for i, title in enumerate(names):
            product = Product.objects.create(
                category=category,
                name=title,
                slug=f"{slug}-{i}",
                brand_colour=brand,
                delivery_hours=12,
                status="active",
            )
            Plan.objects.create(
                product=product,
                title="۱ ماهه",
                cost_price=1,
                sale_price=Decimal(1_000_000 + 10_000 * (order * 4 + i)),
            )
            products[title] = product
    return products


def stop_time(page) -> None:
    """Paused fake clock so only run_for advances browser timers."""
    start = datetime(2030, 1, 1)
    page.clock.install(time=start)
    page.clock.pause_at(start + timedelta(seconds=1))


def test_hover_focus_and_elapsed_time_leave_the_showcase_closed_and_still(
    browser, live_server, catalog
):
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    stop_time(page)
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        card = page.locator("[data-showcase-card]")
        triggers = page.locator("[data-showcase-trigger]")
        expect(triggers).to_have_count(12)
        expect(card).to_be_hidden()
        assert (
            triggers.evaluate_all("els => els.map(e => e.getAttribute('aria-expanded'))")
            == ["false"] * 12
        )

        before_boxes = page.locator(".po-node").evaluate_all(
            "els => els.map(e => { const r = e.getBoundingClientRect(); return [r.x, r.y]; })"
        )
        triggers.nth(5).hover()
        triggers.nth(9).focus()
        page.locator('.v-hero__chip[data-dept="media"]').hover()
        page.clock.run_for(8000)
        expect(card).to_be_hidden()
        assert (
            triggers.evaluate_all("els => els.map(e => e.getAttribute('aria-expanded'))")
            == ["false"] * 12
        )
        after_boxes = page.locator(".po-node").evaluate_all(
            "els => els.map(e => { const r = e.getBoundingClientRect(); return [r.x, r.y]; })"
        )
        assert after_boxes == before_boxes
    finally:
        page.close()


def test_clicking_a_tile_opens_its_row_card_with_brand_tint_price_and_delivery(
    browser, live_server, catalog
):
    jetbrains = catalog["JetBrains All Products"]
    Plan.objects.create(product=jetbrains, title="۱ ساله", cost_price=1, sale_price=9_000_000)
    price = format_toman(jetbrains.plans.order_by("sale_price").first().sale_price, with_unit=False)

    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        card = page.locator("[data-showcase-card]")
        triggers = page.locator("[data-showcase-trigger]")
        jb_tile = page.locator("[data-showcase-trigger]", has_text=jetbrains.name)
        expect(jb_tile).to_have_accessible_name(
            re.compile(rf"^{jetbrains.name}\s*، از {price} تومان\s*، تحویل تا ۱۲ ساعت\s*$")
        )

        jb_tile.click()
        expect(card).to_be_visible()
        expect(jb_tile).to_have_attribute("aria-expanded", "true")
        assert (
            triggers.evaluate_all(
                "els => els.filter(e => e.getAttribute('aria-expanded') === 'true').length"
            )
            == 1
        )
        expect(card.locator(".po-card__name")).to_have_text(jetbrains.name)
        expect(card.locator(".po-card__dept")).to_have_text("برنامه‌نویسی")
        expect(card.locator(".po-price")).to_have_text(re.compile(rf"از\s*{price}\s*تومان"))
        expect(card.locator(".po-card__sla")).to_have_text("تحویل تا ۱۲ ساعت")
        go = card.locator(".po-card__go")
        expect(go).to_have_attribute("href", jetbrains.get_absolute_url())
        expect(go).to_have_accessible_name(re.compile(rf"دیدن محصول.*{jetbrains.name}"))

        number = card.locator(".price__num")
        assert number.evaluate("e => getComputedStyle(e).fontWeight") == "800"
        assert page.locator(".pcard .price__num").first.evaluate(
            "e => getComputedStyle(e).fontFamily"
        ) == number.evaluate("e => getComputedStyle(e).fontFamily")

        jb_bg = card.evaluate("e => getComputedStyle(e).backgroundColor")
        assert jb_bg not in ("rgba(0, 0, 0, 0)", "rgb(255, 255, 255)"), jb_bg

        jb_tile.click()
        expect(card).to_be_hidden()
        expect(jb_tile).to_have_attribute("aria-expanded", "false")
    finally:
        page.close()


def test_space_and_enter_switch_or_open_a_tile_and_close_button_restores_focus(
    browser, live_server, catalog
):
    jetbrains = catalog["JetBrains All Products"]
    spotify = catalog["Spotify Premium"]
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        card = page.locator("[data-showcase-card]")
        jb_tile = page.locator("[data-showcase-trigger]", has_text=jetbrains.name)
        sp_tile = page.locator("[data-showcase-trigger]", has_text=spotify.name)

        jb_tile.focus()
        page.keyboard.press("Enter")
        expect(card).to_be_visible()
        jb_bg = card.evaluate("e => getComputedStyle(e).backgroundColor")

        sp_tile.focus()
        page.keyboard.press(" ")
        expect(card.locator(".po-card__name")).to_have_text(spotify.name)
        expect(sp_tile).to_have_attribute("aria-expanded", "true")
        expect(jb_tile).to_have_attribute("aria-expanded", "false")
        sp_bg = card.evaluate("e => getComputedStyle(e).backgroundColor")
        assert sp_bg not in ("rgba(0, 0, 0, 0)", "rgb(255, 255, 255)") and sp_bg != jb_bg

        card.locator("[data-showcase-close]").click()
        expect(card).to_be_hidden()
        expect(sp_tile).to_be_focused()
    finally:
        page.close()


def test_modified_click_on_a_tile_is_left_to_the_browser(browser, live_server, catalog):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        prevented = page.locator("[data-showcase-trigger]").first.evaluate(
            "el => !el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, button: 0, ctrlKey: true}))"
        )
        assert prevented is False
        expect(page.locator("[data-showcase-card]")).to_be_hidden()
    finally:
        page.close()


def test_clicking_a_tile_focuses_it_so_escape_closes_the_card(browser, live_server, catalog):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        main = page.locator("#main")
        first = page.locator("[data-showcase-trigger]").first
        card = page.locator("[data-showcase-card]")

        main.focus()
        expect(main).to_be_focused()
        first.evaluate(
            "el => el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, button: 0}))"
        )
        expect(card).to_be_visible()
        expect(first).to_be_focused()

        page.keyboard.press("Escape")
        expect(card).to_be_hidden()
        expect(first).to_be_focused()
    finally:
        page.close()


def test_repeated_space_keydown_leaves_the_opened_card_open(browser, live_server, catalog):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        first = page.locator("[data-showcase-trigger]").first
        card = page.locator("[data-showcase-card]")

        first.focus()
        page.keyboard.press(" ")
        expect(card).to_be_visible()

        prevented = first.evaluate(
            "el => !el.dispatchEvent(new KeyboardEvent('keydown', {key: ' ', bubbles: true, cancelable: true, repeat: true}))"
        )
        assert prevented is True
        expect(card).to_be_visible()
        expect(first).to_have_attribute("aria-expanded", "true")
    finally:
        page.close()


@pytest.mark.parametrize(
    "width,cols,pick_index,row_end_index",
    [(1440, 4, 1, 3), (900, 3, 1, 2)],
)
def test_tab_and_shift_tab_follow_visual_row_order_in_three_and_four_columns(
    browser, live_server, catalog, width, cols, pick_index, row_end_index
):
    page = browser.new_page(viewport={"width": width, "height": 950})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        page.evaluate("() => document.fonts.ready")
        triggers = page.locator("[data-showcase-trigger]")
        card = page.locator("[data-showcase-card]")

        picked = triggers.nth(pick_index)
        picked.focus()
        page.keyboard.press("Enter")
        expect(card).to_be_visible()
        expect(picked).to_be_focused()

        row1_bottom = max(
            triggers.nth(i).bounding_box()["y"] + triggers.nth(i).bounding_box()["height"]
            for i in range(cols)
        )
        row2_top = triggers.nth(cols).bounding_box()["y"]
        card_box = card.bounding_box()
        assert row1_bottom <= card_box["y"] + 1
        assert card_box["y"] + card_box["height"] <= row2_top + 1

        for rest in range(pick_index + 1, row_end_index + 1):
            page.keyboard.press("Tab")
            expect(triggers.nth(rest)).to_be_focused()

        go = card.locator(".po-card__go")
        close_btn = card.locator(".po-card__close")

        page.keyboard.press("Tab")
        expect(go).to_be_focused()
        assert go.evaluate("e => getComputedStyle(e).outlineStyle") != "none"
        assert go.bounding_box()["height"] >= 44

        page.keyboard.press("Tab")
        expect(close_btn).to_be_focused()
        assert close_btn.evaluate("e => getComputedStyle(e).outlineStyle") != "none"
        close_box = close_btn.bounding_box()
        assert close_box["width"] >= 44 and close_box["height"] >= 44
        assert triggers.first.bounding_box()["height"] >= 44

        page.keyboard.press("Tab")
        expect(triggers.nth(row_end_index + 1)).to_be_focused()

        page.keyboard.press("Shift+Tab")
        expect(close_btn).to_be_focused()
        page.keyboard.press("Shift+Tab")
        expect(go).to_be_focused()
        page.keyboard.press("Shift+Tab")
        expect(triggers.nth(row_end_index)).to_be_focused()
    finally:
        page.close()


def test_escape_inside_the_opened_card_closes_it_and_returns_focus_to_its_tile(
    browser, live_server, catalog
):
    page = browser.new_page(viewport={"width": 1440, "height": 950})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        picked = page.locator("[data-showcase-trigger]").nth(1)
        card = page.locator("[data-showcase-card]")
        picked.focus()
        page.keyboard.press("Enter")
        card.locator(".po-card__go").focus()
        page.keyboard.press("Escape")
        expect(card).to_be_hidden()
        expect(picked).to_be_focused()
    finally:
        page.close()


def test_resizing_across_column_counts_moves_the_card_and_preserves_focus(
    browser, live_server, catalog
):
    page = browser.new_page(viewport={"width": 1440, "height": 950})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        triggers = page.locator("[data-showcase-trigger]")
        card = page.locator("[data-showcase-card]")
        picked = triggers.nth(1)
        picked.focus()
        page.keyboard.press("Enter")
        go = card.locator(".po-card__go")
        go.focus()
        expect(go).to_be_focused()

        page.set_viewport_size({"width": 900, "height": 950})
        row1_3col_bottom = max(
            triggers.nth(i).bounding_box()["y"] + triggers.nth(i).bounding_box()["height"]
            for i in range(3)
        )
        row2_3col_top = triggers.nth(3).bounding_box()["y"]
        moved_box = card.bounding_box()
        assert row1_3col_bottom <= moved_box["y"] + 1
        assert moved_box["y"] + moved_box["height"] <= row2_3col_top + 1
        expect(go).to_be_focused()

        page.keyboard.press("Escape")
        expect(card).to_be_hidden()
        expect(picked).to_be_focused()
    finally:
        page.close()


@pytest.mark.parametrize("width", [761, 1000, 1440])
def test_without_javascript_every_service_is_a_real_link(browser, live_server, catalog, width):
    page = browser.new_page(viewport={"width": width, "height": 900}, java_script_enabled=False)
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        scene = page.locator("[data-hero-scene]")
        expect(scene).to_be_visible()
        expect(page.locator("[data-showcase-card]")).to_be_hidden()
        triggers = page.locator("[data-showcase-trigger]")
        expect(triggers).to_have_count(12)
        expect(triggers.nth(5)).to_have_accessible_name(re.compile(r"^JetBrains All Products\s*، "))
        hrefs = triggers.evaluate_all("links => links.map(a => a.getAttribute('href'))")
        assert len(set(hrefs)) == 12
        scene_box = scene.bounding_box()
        title_box = page.locator(".v-hero h1").bounding_box()
        assert (
            scene_box["y"] < title_box["y"] + title_box["height"]
            and title_box["y"] < scene_box["y"] + scene_box["height"]
        )
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        triggers.nth(5).click()
        assert page.url == live_server.url + catalog["JetBrains All Products"].get_absolute_url()
    finally:
        page.close()


def test_first_paint_paints_the_shelf_while_scripts_are_held_and_stays_stable(
    browser, live_server, catalog
):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    held_scripts = []
    held_fonts = []
    released_scripts = False
    released = False
    try:
        page.add_init_script(
            "window.homeShift=0;new PerformanceObserver(xs=>xs.getEntries().forEach(x=>{if(!x.hadRecentInput)window.homeShift+=x.value})).observe({type:'layout-shift',buffered:true});"
        )
        page.route(
            "**/static/js/hero-showcase.js",
            lambda route: route.continue_() if released_scripts else held_scripts.append(route),
        )
        page.route(
            "**/static/js/cart.js",
            lambda route: route.continue_() if released_scripts else held_scripts.append(route),
        )
        page.route(
            "**/*.woff2",
            lambda route: route.continue_() if released else held_fonts.append(route),
        )

        page.goto(live_server.url + "/", wait_until="commit")
        page.wait_for_function(STYLED)
        page.wait_for_function(
            "performance.getEntriesByType('paint').some(x=>x.name==='first-contentful-paint')"
        )
        page.wait_for_function("document.querySelectorAll('[data-showcase-trigger]').length === 12")
        assert len(held_scripts) == 2
        assert len(held_fonts) >= 1
        assert page.locator("[data-showcase-trigger]").first.get_attribute("aria-expanded") is None

        boxes = [tile.bounding_box() for tile in page.locator(".po-tile").all()]
        assert len(boxes) == 12 and all(b and b["width"] > 80 and b["height"] >= 44 for b in boxes)
        assert len({round(b["y"]) for b in boxes}) == 3
        assert len({round(b["x"]) for b in boxes}) == 4

        # Releasing the deferred scripts first must cause zero layout shift of their own.
        released_scripts = True
        while held_scripts:
            held_scripts.pop().continue_()
        expect(page.locator("[data-showcase-trigger]").first).to_have_attribute(
            "aria-expanded", "false"
        )
        page.wait_for_timeout(150)
        assert page.evaluate("window.homeShift") == 0

        # Releasing web fonts afterwards stays well within the 0.1 CLS budget across Linux/Windows fallbacks.
        released = True
        while held_fonts:
            held_fonts.pop().continue_()

        page.wait_for_load_state()
        page.evaluate("() => document.fonts.ready")
        page.wait_for_timeout(300)
        after_boxes = [tile.bounding_box() for tile in page.locator(".po-tile").all()]
        assert all(
            abs(after["height"] - before["height"]) <= 2
            for before, after in zip(boxes, after_boxes, strict=True)
        )
        assert page.evaluate("window.homeShift") < 0.05
        assert page.locator('link[rel="expect"]').count() == 0
        assert (
            page.evaluate(
                "[...document.scripts].filter(s => !s.src && s.type !== 'application/ld+json').length"
            )
            == 0
        )
    finally:
        for route in held_scripts + held_fonts:
            route.continue_()
        page.close()


def test_late_fonts_do_not_move_the_home_hero(browser, live_server, catalog):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        page.add_init_script(
            "window.homeShift=0;new PerformanceObserver(xs=>xs.getEntries().forEach(x=>{if(!x.hadRecentInput)window.homeShift+=x.value})).observe({type:'layout-shift',buffered:true});"
        )
        page.route("**/*.woff2", lambda route: (page.wait_for_timeout(1000), route.continue_()))
        page.goto(live_server.url + "/")
        page.evaluate("() => document.fonts.ready")
        page.wait_for_timeout(300)
        assert page.evaluate("window.homeShift") < 0.01
    finally:
        page.close()


def test_reduced_motion_disables_transitions(browser, live_server, catalog):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        expect(page.locator("html")).to_have_attribute("data-motion", "off")
        tile = page.locator(".po-tile").first
        assert tile.evaluate("e => parseFloat(getComputedStyle(e).transitionDuration)") <= 0.001
        tile.click()
        card = page.locator("[data-showcase-card]")
        expect(card).to_be_visible()
        assert card.evaluate("e => getComputedStyle(e).animationName") == "none"
        assert card.evaluate("e => parseFloat(getComputedStyle(e).animationDuration)") <= 0.001
    finally:
        page.close()


@pytest.mark.parametrize(
    "width,count,discounted",
    [(761, 11, True), (1050, 12, False), (1051, 10, True), (1440, 1, True)],
)
def test_long_content_and_partial_rows_fit_at_column_boundaries(
    browser, live_server, catalog, width, count, discounted
):
    shelf = [names[i] for i in range(4) for _, (_, _, _, names) in DEPARTMENTS.items()]
    Product.objects.filter(name__in=shelf[count:]).update(status="draft")

    targets = [catalog[shelf[0]]]
    if count > 1:
        targets.append(catalog[shelf[count - 1]])
    for idx, item in enumerate(targets):
        item.name = LONG_NAME if idx == 0 else f"{LONG_NAME} {idx}"
        item.delivery_note = LONG_NOTE
        item.save()
        item.plans.update(sale_price=12_345_678)
        if discounted:
            item.plans.update(
                sale_price=99_345_678,
                promo_price=12_345_678,
                promo_ends_at=timezone.now() + timedelta(days=10),
            )
        Plan.objects.create(product=item, title="۱ ساله", cost_price=1, sale_price=199_000_000)

    page = browser.new_page(viewport={"width": width, "height": 1000})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        page.evaluate("() => document.fonts.ready")
        triggers = page.locator("[data-showcase-trigger]")
        expect(triggers).to_have_count(count)
        assert page.evaluate(DETECT) == []

        for check_index in {0, count - 1}:
            triggers.nth(check_index).click()
            card = page.locator("[data-showcase-card]")
            expect(card).to_be_visible()
            expect(card.locator(".po-price")).to_have_text(re.compile(r"از.*۱۲,۳۴۵,۶۷۸\s*تومان"))
            expect(card.locator(".price__was")).to_have_count(1 if discounted else 0)
            assert page.evaluate(SMALLEST_TEXT, "[data-showcase-card]") >= 12
            assert page.evaluate(DETECT) == []
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        expect(triggers.first).to_have_accessible_name(re.compile(rf"^{LONG_NAME}.*{LONG_NOTE}"))
    finally:
        page.close()


@pytest.mark.parametrize("width", [320, 390, 760])
def test_on_a_phone_the_hero_ends_at_its_buttons(browser, live_server, catalog, width):
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        page.evaluate("() => document.fonts.ready")
        expect(page.locator("[data-hero-scene]")).to_be_hidden()
        hero = page.locator(".v-hero").bounding_box()
        actions = page.locator(".v-hero__actions").bounding_box()
        assert hero["y"] + hero["height"] - (actions["y"] + actions["height"]) < 60
        assert page.evaluate(DETECT) == []
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        page.close()


def test_holding_the_showcase_script_on_a_phone_does_not_block_search_suggestions(
    browser, live_server, catalog
):
    page = browser.new_page(viewport={"width": 390, "height": 844})
    held = []
    released = False
    try:

        def hold_showcase(route):
            if released:
                route.continue_()
            else:
                held.append(route)

        page.route("**/static/js/hero-showcase.js", hold_showcase)
        page.goto(live_server.url + "/", wait_until="commit")
        page.wait_for_function(STYLED)
        deadline = time.monotonic() + 3
        while not held and time.monotonic() < deadline:
            page.wait_for_timeout(50)
        assert len(held) == 1

        search = page.locator('input[name="q"]')
        expect(search).to_have_attribute("role", "combobox", timeout=2000)
        search.fill("ChatGPT")
        expect(page.locator("#search-suggest [role='option']")).to_have_count(1, timeout=3000)
        assert len(held) == 1
    finally:
        released = True
        for route in held:
            route.continue_()
        page.close()


def test_an_empty_catalogue_omits_the_showcase_and_renders_one_empty_state(browser, live_server):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        expect(page.locator("[data-hero-scene]")).to_have_count(0)
        expect(page.locator('script[src*="hero-showcase.js"]')).to_have_count(0)
        expect(page.locator(".v-empty")).to_have_count(1)
        expect(page.locator(".v-empty")).to_have_text("فعلاً محصولی برای فروش نداریم.")
        assert errors == []
    finally:
        page.close()


def test_a_free_service_reads_free_in_the_opened_card(browser, live_server, catalog):
    Plan.objects.filter(product=catalog["ChatGPT Plus"]).update(sale_price=0)
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        page.locator("[data-showcase-trigger]").first.click()
        expect(page.locator("[data-showcase-card] .po-price")).to_have_text("رایگان")
    finally:
        page.close()


def test_slow_server_rendering_does_not_expire_a_valid_offer_early(
    browser, live_server, catalog, monkeypatch
):
    from django.shortcuts import render as django_render

    import apps.catalog.views as catalog_views

    plan = catalog["ChatGPT Plus"].plans.get()
    plan.promo_price = Decimal(500_000)
    before = format_toman(500_000, with_unit=False)
    after = format_toman(plan.sale_price, with_unit=False)

    def slow_render(request, template_name, context=None, *args, **kwargs):
        time.sleep(3.0)
        return django_render(request, template_name, context, *args, **kwargs)

    monkeypatch.setattr(catalog_views, "render", slow_render)
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        plan.promo_ends_at = timezone.now() + timedelta(seconds=5.6)
        plan.save()
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        first = page.locator("[data-showcase-trigger]").first
        first.click()
        card = page.locator("[data-showcase-card]")
        expect(card.locator(".price__num")).to_have_text(before, timeout=500)
        expect(card.locator(".price__was")).to_have_text(re.compile(rf"{after}$"), timeout=500)
    finally:
        page.close()


def test_an_open_visible_card_updates_its_price_when_the_offer_expires(
    browser, live_server, catalog
):
    plan = catalog["ChatGPT Plus"].plans.get()
    plan.promo_price = Decimal(500_000)
    before = format_toman(500_000, with_unit=False)
    after = format_toman(plan.sale_price, with_unit=False)

    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    stop_time(page)
    try:
        plan.promo_ends_at = timezone.now() + timedelta(seconds=20.4)
        plan.save()
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        first = page.locator("[data-showcase-trigger]").first
        first.click()
        card = page.locator("[data-showcase-card]")
        price_num = card.locator(".price__num")
        expect(price_num).to_have_text(before)
        expect(card.locator(".price__was")).to_have_text(re.compile(rf"{after}$"))

        remaining_ms = page.evaluate(
            "() => (+document.querySelectorAll('[data-showcase-item] template[data-from]')[1].dataset.from) * 1000 - performance.now()"
        )
        assert remaining_ms > 5_000
        page.clock.run_for(int(remaining_ms - 400))
        assert price_num.inner_text() == before

        page.clock.run_for(600)
        expect(price_num).to_have_text(after)
        expect(card.locator(".price__was")).to_have_count(0)
        expect(first).to_have_accessible_name(re.compile(rf"^ChatGPT Plus\s*، {after} تومان\s*، "))
    finally:
        page.close()


def test_crossing_the_deadline_during_a_timer_check_still_expires_the_final_offer(
    browser, live_server, catalog
):
    plan = catalog["ChatGPT Plus"].plans.get()
    plan.promo_price = Decimal(500_000)
    before = format_toman(500_000, with_unit=False)
    after = format_toman(plan.sale_price, with_unit=False)

    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    stop_time(page)
    try:
        plan.promo_ends_at = timezone.now() + timedelta(seconds=20)
        plan.save()
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        first = page.locator("[data-showcase-trigger]").first
        first.click()
        card = page.locator("[data-showcase-card]")
        price_num = card.locator(".price__num")
        expect(price_num).to_have_text(before)
        expect(first).to_have_accessible_name(
            re.compile(rf"^ChatGPT Plus\s*، قیمت قبلی {after}\s*قیمت با تخفیف {before} تومان\s*، ")
        )

        page.evaluate("""() => {
                const orig = performance.now.bind(performance);
                const nav = performance.getEntriesByType?.('navigation')?.[0];
                const born = nav && nav.requestStart > 0 && nav.requestStart <= orig() ? nav.requestStart : 0;
                const from = +document.querySelectorAll('[data-showcase-item] template[data-from]')[1].dataset.from;
                const deadline = born + from * 1000;
                let calls = 0, sawReprice = false, crossed = false;
                performance.now = () => {
                    const stack = new Error().stack || '';
                    if (!stack.includes('hero-showcase.js')) return orig();
                    if (stack.includes('reprice')) sawReprice = true;
                    else if (sawReprice || ++calls > 1) crossed = true;
                    return crossed ? deadline + 1 : deadline - 1;
                };
            }""")
        page.clock.run_for(2_000)
        expect(price_num).to_have_text(after, timeout=500)
        expect(card.locator(".price__was")).to_have_count(0)
        expect(first).to_have_accessible_name(
            re.compile(rf"^ChatGPT Plus\s*، {after} تومان\s*، "), timeout=500
        )
    finally:
        page.close()


def test_held_html_delivery_past_a_promo_deadline_starts_with_the_post_promo_price(
    browser, live_server, catalog
):
    plan = catalog["ChatGPT Plus"].plans.get()
    plan.promo_price = Decimal(500_000)
    plan.promo_ends_at = timezone.now() + timedelta(seconds=2)
    plan.save()
    before = format_toman(500_000, with_unit=False)
    after = format_toman(plan.sale_price, with_unit=False)

    page = browser.new_page(viewport={"width": 1440, "height": 900})
    fetched_bodies: list[str] = []
    try:

        def hold_document(route):
            resp = route.fetch()
            fetched_bodies.append(resp.text())
            time.sleep(2.6)
            route.fulfill(response=resp)

        page.route(live_server.url + "/", hold_document, times=1)
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        assert fetched_bodies and before in fetched_bodies[0]
        first = page.locator("[data-showcase-trigger]").first
        expect(first).to_have_accessible_name(re.compile(rf"^ChatGPT Plus\s*، {after} تومان\s*، "))
        first.click()
        expect(page.locator("[data-showcase-card] .price__num")).to_have_text(after)
        expect(page.locator("[data-showcase-card] .price__was")).to_have_count(0)
    finally:
        page.close()


def test_held_deferred_script_past_a_promo_deadline_starts_with_the_post_promo_price(
    browser, live_server, catalog
):
    plan = catalog["ChatGPT Plus"].plans.get()
    plan.promo_price = Decimal(500_000)
    plan.promo_ends_at = timezone.now() + timedelta(seconds=2)
    plan.save()
    after = format_toman(plan.sale_price, with_unit=False)

    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:

        def hold_script(route):
            time.sleep(2.6)
            route.continue_()

        page.route("**/static/js/hero-showcase.js", hold_script, times=1)
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        first = page.locator("[data-showcase-trigger]").first
        expect(first).to_have_accessible_name(re.compile(rf"^ChatGPT Plus\s*، {after} تومان\s*، "))
        first.click()
        expect(page.locator("[data-showcase-card] .price__num")).to_have_text(after)
        expect(page.locator("[data-showcase-card] .price__was")).to_have_count(0)
    finally:
        page.close()


def test_the_price_check_rests_while_hidden_and_updates_without_losing_focus(
    browser, live_server, catalog
):
    plan = catalog["ChatGPT Plus"].plans.get()
    plan.promo_price = Decimal(500_000)
    plan.promo_ends_at = timezone.now() + timedelta(seconds=60)
    plan.save()
    before = format_toman(500_000, with_unit=False)
    after = format_toman(plan.sale_price, with_unit=False)

    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    stop_time(page)
    try:
        page.goto(live_server.url + "/")
        page.wait_for_function(STYLED)
        first = page.locator("[data-showcase-trigger]").first
        expect(first).to_have_accessible_name(
            re.compile(rf"^ChatGPT Plus\s*، قیمت قبلی {after}\s*قیمت با تخفیف {before} تومان\s*، ")
        )
        first.click()
        card = page.locator("[data-showcase-card]")
        price_num = card.locator(".price__num")
        expect(price_num).to_have_text(before)
        expect(card.locator(".price__was")).to_have_text(re.compile(rf"{after}$"))

        go = card.locator(".po-card__go")
        go.focus()
        expect(go).to_be_focused()

        page.evaluate(
            "Object.defineProperty(document,'hidden',{value:true,configurable:true});"
            "document.dispatchEvent(new Event('visibilitychange'))"
        )
        page.clock.run_for(62_000)
        assert price_num.inner_text() == before

        page.evaluate(
            "Object.defineProperty(document,'hidden',{value:false,configurable:true});"
            "document.dispatchEvent(new Event('visibilitychange'))"
        )
        expect(price_num).to_have_text(after)
        expect(card.locator(".price__was")).to_have_count(0)
        expect(first).to_have_accessible_name(re.compile(rf"^ChatGPT Plus\s*، {after} تومان\s*، "))
        expect(go).to_be_focused()
    finally:
        page.close()
