"""The panel's shell reached the way a keyboard reaches it: the user menu, the theme
switch, the mobile drawer and the command palette. Unfold binds clicks to elements
no Tab ever lands on, so each of these was a mouse-only control."""

from __future__ import annotations

import re

import pytest
from django.conf import settings
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.catalog.models import Product
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_admin_browser import product as product

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

USER_MENU = "#nav-sidebar button[aria-controls='user-links']"
THEME_BUTTON = "button[aria-label='ظاهر پنل']"


def tab_to(page, selector: str, limit: int = 90) -> None:
    """Press Tab until the focused element matches; a control no Tab reaches fails here."""
    for _ in range(limit):
        page.keyboard.press("Tab")
        if page.evaluate("selector => !!document.activeElement?.matches(selector)", selector):
            return
    raise AssertionError(f"Tab never reached {selector}")


def test_the_user_menu_opens_by_keyboard_and_its_theme_switch_works(open_panel):
    page = open_panel("/admin/")
    tab_to(page, USER_MENU)
    expect(page.locator(USER_MENU)).to_have_attribute("aria-expanded", "false")

    page.keyboard.press("Enter")
    expect(page.locator(USER_MENU)).to_have_attribute("aria-expanded", "true")
    menu = page.locator("#user-links")
    expect(menu).to_be_visible()
    theme_buttons = menu.locator("[role='group'] button")
    page.keyboard.press("Tab")
    expect(theme_buttons.nth(0)).to_be_focused()

    page.keyboard.press("Tab")
    expect(theme_buttons.nth(1)).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"))

    page.keyboard.press("Escape")
    expect(page.locator(USER_MENU)).to_have_attribute("aria-expanded", "false")
    expect(page.locator(USER_MENU)).to_be_focused()


def test_the_login_theme_switch_opens_inside_the_screen(browser, live_server):
    context = browser.new_context(viewport={"width": 390, "height": 800})
    page = context.new_page()
    page.goto(live_server.url + "/admin/login/")

    tab_to(page, THEME_BUTTON, limit=12)
    expect(page.locator(THEME_BUTTON)).to_have_attribute("aria-expanded", "false")
    page.keyboard.press("Enter")
    expect(page.locator(THEME_BUTTON)).to_have_attribute("aria-expanded", "true")

    menu = page.locator("nav.panel-theme-menu")
    expect(menu).to_be_visible()
    box = menu.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390
    assert page.evaluate("document.documentElement.scrollWidth") <= 390

    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    assert page.evaluate("document.documentElement.classList.contains('dark')")
    context.close()


def test_the_drawer_closes_and_the_search_opens_by_keyboard(open_panel):
    page = open_panel("/admin/", width=390)
    page.get_by_role("button", name="منو", exact=True).click()
    close = page.get_by_role("button", name="بستن منو")
    expect(close).to_be_visible()
    close.focus()
    page.keyboard.press("Enter")
    expect(page.locator("#nav-sidebar")).to_be_hidden()

    page.get_by_role("button", name="منو", exact=True).click()
    search = page.locator("#nav-sidebar button", has_text="جستجو")
    # A button still hidden by the drawer's opening cannot take focus; Enter would reach the menu.
    expect(search).to_be_visible()
    search.focus()
    page.keyboard.press("Enter")
    expect(page.locator("#search-input-command")).to_be_focused()


def test_a_date_typed_in_persian_digits_is_saved_in_latin(open_panel, product):
    plan = product.plans.first()
    page = open_panel(f"/admin/catalog/plan/{plan.pk}/change/")
    date = page.locator("#id_promo_ends_at_0")
    date.click()
    page.keyboard.type("۲۰۲۷-۰۳-۲۱")
    expect(date).to_have_value("2027-03-21")
    time = page.locator("#id_promo_ends_at_1")
    time.click()
    page.keyboard.type("۱۲:۳۰:۰۰")
    expect(time).to_have_value("12:30:00")


def test_the_two_halves_of_a_date_field_and_the_list_search_have_names(open_panel):
    page = open_panel("/admin/orders/discountcode/add/")
    label = page.locator(".field-valid_from label").inner_text().strip().rstrip("*").strip()
    for suffix in ("_0", "_1"):
        name = page.locator(f"#id_valid_from{suffix}").get_attribute("aria-label") or ""
        assert name.startswith(label) and len(name) > len(label), name
    page.goto(page.url.split("/orders/")[0] + "/orders/discountcode/")
    assert page.locator("#searchbar").get_attribute("aria-label")


def test_the_palette_points_its_arrows_the_rtl_way_and_counts_in_persian(open_panel):
    page = open_panel("/admin/")
    page.keyboard.press("Control+k")
    search = page.locator("#search-input-command")
    expect(search).to_be_focused()
    search.fill("محصول")
    note = page.locator("#command-results-note")
    expect(note).to_contain_text("نتیجه")
    assert not any(ch in note.inner_text() for ch in "0123456789"), note.inner_text()
    arrows = page.locator("#command-results-list a > .material-symbols-outlined:last-child")
    assert arrows.count() and set(arrows.all_inner_texts()) == {"arrow_back"}

    clear = page.get_by_role("button", name="پاک کردن جستجو")
    expect(clear).to_be_visible()
    search.fill("zzzzنیست")
    expect(page.locator("#command-results-list")).to_contain_text("چیزی پیدا نکردیم")
    clear.focus()
    page.keyboard.press("Enter")
    expect(search).to_have_value("")


def test_a_phone_list_card_shows_the_whole_cell_and_holds_a_long_address(open_panel, product):
    """Unfold's 45px cell height sliced the logo and name of a card, the status and the
    price showed twice, and a 240-character address stretched the users table past the
    screen and pushed every card's value off it."""
    User.objects.create_user("x" * 230 + "@example.test")
    page = open_panel("/admin/catalog/product/", 390)
    cell = page.locator("#result_list th.field-product").first
    assert cell.evaluate("e => e.scrollHeight <= e.clientHeight + 1"), "the name is cut"
    assert not page.locator("#result_list td.field-status_label").first.is_visible()
    assert page.locator(".panel-narrow").first.is_visible(), "positive control"

    for width in (390, 1440):
        users = open_panel("/admin/accounts/user/", width)
        table = users.locator("#result_list")
        assert table.evaluate("e => e.scrollWidth <= e.parentElement.clientWidth + 1"), width
        assert table.evaluate("e => e.getBoundingClientRect().right <= innerWidth + 1"), width


def after(page, selector: str, prop: str = "content") -> str:
    return page.evaluate(
        "([s, p]) => getComputedStyle(document.querySelector(s), '::after')[p]", [selector, prop]
    )


def test_the_transfer_widget_and_the_calendar_run_the_way_the_page_reads(open_panel):
    """Unfold's arrows point as an English page reads: in RTL «add» pointed away from
    the box it fills, and the stacked phone layout kept them sideways."""
    page = open_panel("/admin/orders/discountcode/add/")
    assert after(page, ".selector-add") == '"arrow_back"'
    assert after(page, ".selector-remove") == '"arrow_forward"'
    page.locator("a[id^='calendarlink']").first.click()

    def left_of(name):
        return page.evaluate(
            "n => document.querySelector(`.calendarnav-${n}`).getBoundingClientRect().left", name
        )

    assert left_of("previous") > left_of("next"), "previous month sits on the right"

    phone = open_panel("/admin/orders/discountcode/add/", 390)
    assert after(phone, ".selector-add") == '"arrow_downward"'
    assert after(phone, ".selector-remove") == '"arrow_upward"'


def test_the_sidebar_is_resized_from_its_own_edge_in_rtl(open_panel):
    page = open_panel("/admin/")
    handle = page.locator("#nav-sidebar .panel-resize")
    side = page.locator("#nav-sidebar").bounding_box()
    grip = handle.bounding_box()
    assert abs(grip["x"] + grip["width"] / 2 - side["x"]) <= 6, "the handle is on the inner edge"

    page.mouse.move(grip["x"] + grip["width"] / 2, 300)
    page.mouse.down()
    page.mouse.move(1440 - 300, 300, steps=4)
    page.mouse.up()
    assert abs(page.locator("#nav-sidebar").bounding_box()["width"] - 300) <= 3


def test_the_sign_in_title_is_no_link_coloured(browser, live_server):
    page = browser.new_context(viewport={"width": 390, "height": 800}).new_page()
    page.goto(live_server.url + "/admin/login/")
    brand = page.evaluate(
        "getComputedStyle(document.querySelector('.panel-login-brand bdi')).color"
    )
    title = page.evaluate(
        "getComputedStyle(document.querySelector('.panel-login-brand ~ div h1 > span:last-child')).color"
    )
    assert title == brand


def test_a_history_table_shows_its_fade_where_it_scrolls(open_panel, product):
    LogEntry.objects.create(
        user=User.objects.get(email="operator@example.test"),
        content_type=ContentType.objects.get_for_model(Product),
        object_id=product.pk,
        object_repr=str(product),
        action_flag=CHANGE,
        change_message="x",
    )
    page = open_panel(f"/admin/catalog/product/{product.pk}/history/", 390)
    name = page.evaluate(
        "getComputedStyle(document.querySelector('.panel-history-scroll')).animationName"
    )
    assert name == "panel-scroll-fade"


def test_the_main_button_of_a_custom_page_is_filled_not_outlined(open_panel):
    """The lookup's «پیدا کردن سفارش» looked the same as the plain links beside it."""
    page = open_panel(reverse("admin:orders_order_support_lookup"))
    colour = "e => getComputedStyle(e).backgroundColor"
    main = page.locator("button.order-input-primary").first.evaluate(colour)
    plain = page.evaluate(
        """() => { const b = document.createElement('button'); b.className = 'order-input-action';
        document.body.append(b); return getComputedStyle(b).backgroundColor; }"""
    )
    assert main != plain


def test_the_english_panel_lets_a_persian_run_take_its_own_direction(
    open_panel, product, live_server
):
    """«۵ روز و ۱۶ ساعت» came out as «روز و ۱۶ ساعت ۵», and a Persian plan title typed
    into a field under the left-to-right page read backwards."""
    plan = product.plans.first()
    page = open_panel(f"/admin/catalog/plan/{plan.pk}/change/")
    page.context.add_cookies(
        [{"name": settings.LANGUAGE_COOKIE_NAME, "value": "en", "url": live_server.url}]
    )
    page.reload()
    assert page.evaluate("document.documentElement.dir") == "ltr", "positive control"
    bidi = "s => getComputedStyle(document.querySelector(s)).unicodeBidi"
    assert page.evaluate(bidi, "#id_title") == "plaintext"
    listing = open_panel("/admin/catalog/product/")
    listing.context.add_cookies(
        [{"name": settings.LANGUAGE_COOKIE_NAME, "value": "en", "url": live_server.url}]
    )
    listing.reload()
    assert listing.evaluate(bidi, ".panel-date") == "plaintext"


def test_dark_mode_sidebar_hover_has_accessible_contrast(open_panel):
    """Hovering a sidebar item in dark mode stays readable above WCAG AA 4.5:1."""
    page = open_panel("/admin/")
    page.emulate_media(reduced_motion="reduce")
    page.evaluate("document.documentElement.classList.add('dark')")
    mail_link = page.locator("#nav-sidebar a", has_text="سابقه‌ی ارسال ایمیل‌ها")
    expect(mail_link).to_be_visible()
    mail_link.hover()
    info = mail_link.evaluate("""el => {
            const parse = str => (str.match(/[\\d.]+/g) || []).slice(0, 3).map(Number);
            const lum = ([r, g, b]) => [r, g, b].map(v => {
                const c = v / 255;
                return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
            }).reduce((acc, c, i) => acc + c * [0.2126, 0.7152, 0.0722][i], 0);
            const style = getComputedStyle(el);
            const fg = lum(parse(style.color));
            const bg = lum(parse(style.backgroundColor));
            return {
                color: style.color,
                bg: style.backgroundColor,
                ratio: (Math.max(fg, bg) + 0.05) / (Math.min(fg, bg) + 0.05),
            };
        }""")
    assert info["ratio"] >= 4.5, f"Dark sidebar hover contrast too low: {info}"


def test_palette_keeps_private_customer_results_out_of_local_storage_history(open_panel):
    """Selecting a customer in Ctrl+K must never persist their phone or email in localStorage."""
    User.objects.create_user("private-history@example.test", phone="09129998877")
    page = open_panel("/admin/")
    page.keyboard.press("Control+k")
    search = page.locator("#search-input-command")
    expect(search).to_be_focused()
    search.fill("09129998877")
    hit = page.locator("#command-results-list a[data-no-history='1']").first
    expect(hit).to_be_visible()
    hit.click()
    page.wait_for_load_state("domcontentloaded")
    stored = page.evaluate("localStorage.getItem('commandHistory') || '[]'")
    assert "09129998877" not in stored
    assert "private-history@example.test" not in stored
    assert "/accounts/user/" not in stored


def test_palette_clear_resets_results_selection_and_discards_pending_response(open_panel):
    """Clearing Ctrl+K resets rendered results and keyboard selection, and discards any
    pending search response that arrives for the cleared term."""
    User.objects.create_user("clear-palette@example.test", phone="09128887766")
    page = open_panel("/admin/")
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))

    page.keyboard.press("Control+k")
    search = page.locator("#search-input-command")
    expect(search).to_be_focused()
    search.fill("09128887766")
    hit = page.locator("#command-results-list a").first
    expect(hit).to_be_visible()

    # Move keyboard selection onto the first result, then clear via the clear button.
    search.press("ArrowDown")
    selected_before = page.evaluate(
        "() => Alpine.$data(document.querySelector('[x-data=\"searchCommand()\"]')).currentIndex"
    )
    assert selected_before == 1

    page.locator(".panel-command-clear").click()
    expect(search).to_have_value("")
    expect(page.locator("#command-results-list")).to_have_count(0)
    state_after_clear = page.evaluate("""() => {
        const d = Alpine.$data(document.querySelector('[x-data="searchCommand()"]'));
        return { currentIndex: d.currentIndex, totalItems: d.totalItems, hasResponse: d.hasResponse };
    }""")
    assert state_after_clear["currentIndex"] == 0
    assert state_after_clear["totalItems"] == 0
    assert state_after_clear["hasResponse"] is False

    # Pressing Enter after clearing must not navigate to the cleared item or throw a page error.
    url_before_enter = page.url
    search.press("Enter")
    assert page.url == url_before_enter

    # Pending response for a cleared term must be aborted and discarded if it resolves late
    # (also proves re-entering the same query after clicking clear triggers a new search).
    search_path = reverse("admin:search")
    page.evaluate(f"""() => {{
        window.__aborted = false;
        const origOpen = XMLHttpRequest.prototype.open;
        const origSend = XMLHttpRequest.prototype.send;
        const origAbort = XMLHttpRequest.prototype.abort;
        XMLHttpRequest.prototype.open = function(method, url, ...rest) {{
            this.__isSearch = String(url).includes({search_path!r});
            return origOpen.call(this, method, url, ...rest);
        }};
        XMLHttpRequest.prototype.abort = function() {{
            if (this.__isSearch) {{
                window.__aborted = true;
                return; // Keep XHR deliverable so we also verify beforeSwap discards a late reply.
            }}
            return origAbort.call(this);
        }};
        XMLHttpRequest.prototype.send = function(body) {{
            if (this.__isSearch) {{
                const xhr = this;
                window.__releaseSearchXhr = () => origSend.call(xhr, body);
                return;
            }}
            return origSend.call(this, body);
        }};
    }}""")
    page.route(
        f"**{search_path}*",
        lambda route: route.fulfill(
            status=200,
            content_type="text/html",
            body=(
                '<ul id="command-results-list"><li><a href="/admin/accounts/user/1/change/">'
                "Late Stale Hit</a></li></ul>"
                '<span id="command-results-note">1</span>'
            ),
        ),
    )
    search.fill("09128887766")
    page.wait_for_function("() => typeof window.__releaseSearchXhr === 'function'", timeout=3_000)
    # Clear the input via user input before the in-flight response delivers.
    search.fill("")
    assert page.evaluate("() => window.__aborted === true")
    page.evaluate("() => window.__releaseSearchXhr()")
    page.wait_for_timeout(200)

    expect(search).to_have_value("")
    expect(page.locator("#command-results-list")).to_have_count(0)
    assert page.locator("#command-results").inner_text().strip() == ""
    final_state = page.evaluate("""() => {
        const d = Alpine.$data(document.querySelector('[x-data="searchCommand()"]'));
        return { currentIndex: d.currentIndex, totalItems: d.totalItems };
    }""")
    assert final_state["currentIndex"] == 0
    assert final_state["totalItems"] == 0
    assert not errors, errors
