"""The panel's shell reached the way a keyboard reaches it: the user menu, the theme
switch, the mobile drawer and the command palette. Unfold binds clicks to elements
no Tab ever lands on, so each of these was a mouse-only control."""

from __future__ import annotations

import re
from unittest import mock

import pytest
from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.catalog.models import Product
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_admin_browser import product as product
from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.clock import TEHRAN
from apps.orders.services import OrderLine, place_order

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


@pytest.mark.parametrize(
    "opener, menu",
    [
        (".panel-more", ".panel-more + ul"),
        ("[x-ref^=relatedWidgetWrapper]", ".related-widget-wrapper-link"),
    ],
)
def test_escape_closes_a_small_menu_from_its_button(open_panel, product, opener, menu):
    """The focus stays on the button that opened it, outside the menu, where Unfold hears nothing."""
    page = open_panel(f"/admin/catalog/product/{product.pk}/change/", width=390)
    page.locator(opener).first.click()
    expect(page.locator(menu).first).to_be_visible()

    page.keyboard.press("Escape")

    expect(page.locator(menu).first).to_be_hidden()


def test_the_header_links_of_a_phone_open_over_the_page_beside_their_button(open_panel, product):
    """Without an edge or a layer of their own they melted into the text below, or lay under it."""
    page = open_panel(f"/admin/catalog/product/{product.pk}/change/", width=390)
    page.locator(".panel-more").click()
    menu = page.locator(".panel-more + ul")
    expect(menu).to_be_visible()

    assert menu.evaluate("""menu => {
          const box = menu.getBoundingClientRect();
          const button = menu.previousElementSibling.getBoundingClientRect();
          const last = menu.querySelector("li:last-child a").getBoundingClientRect();
          const top = document.elementFromPoint(last.x + last.width / 2, last.y + last.height / 2);
          return {
            beside: Math.abs(box.left - button.left) < 1,
            narrow: box.width < innerWidth - 32,
            onTop: menu.contains(top),
            edged: getComputedStyle(menu).borderTopWidth,
          };
        }""") == {"beside": True, "narrow": True, "onTop": True, "edged": "1px"}


def test_the_menu_beside_a_related_record_is_worked_by_keyboard(open_panel, product):
    page = open_panel(f"/admin/catalog/product/{product.pk}/change/")
    opener = page.get_by_role("button", name=re.compile("افزودن دسته‌بندی"))
    opener.focus()

    page.keyboard.press("Enter")
    expect(page.locator("#related-widget-wrapper-category a[href]").first).to_be_focused()

    page.keyboard.press("Escape")
    expect(page.locator("#related-widget-wrapper-category")).to_be_hidden()
    expect(opener).to_be_focused()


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
    # The box takes Jalali dates now, with either separator, and writes them the panel's way.
    page.keyboard.type("۱۴۰۵-۱۲-۲۹")
    expect(date).to_have_value("1405/12/29")
    time = page.locator("#id_promo_ends_at_1")
    time.click()
    page.keyboard.type("۱۲:۳۰:۰۰")
    expect(time).to_have_value("12:30:00")
    page.locator("#id_promo_price").fill("1000")
    page.locator('[name="_save"]').click()
    page.wait_for_url("**/admin/catalog/plan/")
    plan.refresh_from_db()
    assert plan.promo_ends_at.astimezone(TEHRAN).isoformat() == "2027-03-20T12:30:00+03:30"


def test_the_two_halves_of_a_date_field_and_the_list_search_have_names(open_panel):
    page = open_panel("/admin/orders/discountcode/add/")
    label = page.locator(".field-valid_from .field-line__head label").inner_text()
    label = label.strip().rstrip("*").strip()
    for suffix, part in (("_0", "تاریخ"), ("_1", "ساعت")):
        name = page.locator(f"#id_valid_from{suffix}").get_attribute("aria-label") or ""
        assert name == f"{part} {label}"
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
    assert after(page, ".selector-add") == '"arrow_back" / ""'
    assert after(page, ".selector-remove") == '"arrow_forward" / ""'
    page.locator("[data-box-open]").first.click()

    def left_of(name):
        box = page.locator(".date-panel").get_by_role("button", name=name).bounding_box()
        assert box
        return box["x"]

    assert left_of("ماه قبل") > left_of("ماه بعد"), "previous month sits on the right"
    days = [page.locator(".date-panel thead th").nth(n).bounding_box()["x"] for n in (0, 6)]
    assert days[0] > days[1], "the week starts with Saturday on the right"

    phone = open_panel("/admin/orders/discountcode/add/", 390)
    assert after(phone, ".selector-add") == '"arrow_downward" / ""'
    assert after(phone, ".selector-remove") == '"arrow_upward" / ""'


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


@pytest.mark.parametrize("width", [390, 320])
def test_a_history_is_read_whole_on_a_phone(open_panel, product, width):
    """The table was cut off sideways, in the middle of what had been changed."""
    LogEntry.objects.create(
        user=User.objects.get(email="operator@example.test"),
        content_type=ContentType.objects.get_for_model(Product),
        object_id=product.pk,
        object_repr=str(product),
        action_flag=CHANGE,
        change_message="قیمت فروش، قیمت تخفیفی و پایان تخفیف پلن یک‌ماهه تغییر کرد. " * 3,
    )
    page = open_panel(f"/admin/catalog/product/{product.pk}/history/", width)
    assert page.locator(".panel-history-scroll").evaluate("e => e.scrollWidth <= e.clientWidth")
    change = page.locator(".panel-history tbody td").last.bounding_box()
    assert change and change["x"] >= 0 and change["x"] + change["width"] <= width, change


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


@pytest.mark.parametrize("width", [390, 1440])
def test_the_error_pages_button_looks_as_it_does_in_the_shop(open_panel, live_server, width):
    colours = """() => { const drawn = getComputedStyle(document.querySelector('.btn--primary'));
        return [drawn.backgroundColor, drawn.color]; }"""
    with (
        mock.patch("apps.catalog.dashboard.dashboard_callback", side_effect=RuntimeError),
        mock.patch("apps.catalog.views.render", side_effect=RuntimeError),
    ):
        page = open_panel(reverse("admin:index"), width=width)
        assert page.locator("main a.btn--primary").inner_text() == "بازگشت به پنل مدیریت"
        in_panel = page.evaluate(colours)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.goto(live_server.url + reverse("faq"))
        assert page.locator(".notfound__code").inner_text() == "۵۰۰"
    assert in_panel == page.evaluate(colours)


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
    mail_link = page.locator("#nav-sidebar a", has_text="تاریخچه‌ی ارسال ایمیل‌ها")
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


def staff_actions(operator, products) -> None:
    kind = ContentType.objects.get_for_model(Product)
    for edited in products:
        LogEntry.objects.create(
            user=operator,
            content_type=kind,
            object_id=edited.pk,
            object_repr=str(edited),
            action_flag=CHANGE,
            change_message="[]",
        )


@pytest.mark.parametrize("width", [390, 1440])
def test_every_part_of_the_first_page_opens_what_it_says(open_panel, product, width):
    """The recent rows' overlay had no frame of its own and lay over the whole page: a press on
    a job opened the last thing that had been edited."""
    staff_actions(User.objects.get(email="operator@example.test"), [product] * 7)
    page = open_panel("/admin/", width)
    expect(page.locator(".recent-list li").first).to_be_visible()
    wrong = page.evaluate("""() => [...document.querySelectorAll('.panel-home a[href]')]
        .filter(link => link.checkVisibility()).filter(link => {
            link.scrollIntoView({block: 'center'});
            const box = link.getBoundingClientRect();
            const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
            return !link.contains(hit);
        }).map(link => link.textContent.trim())""")
    assert not wrong, wrong

    job = page.locator(".home-links a").first
    address = job.get_attribute("href")
    job.click()
    page.wait_for_url(f"**{address}")


@pytest.mark.parametrize("width", [390, 1000, 1440, 1920])
def test_every_line_of_work_has_its_action_in_one_column(open_panel, product, settings, width):
    """The long line about a stopped program pushed its action onto a second line."""
    # An order encrypts the details of its product, so the test brings its own key.
    settings.FIELD_ENCRYPTION_KEY = Fernet.generate_key().decode()
    settings.FIELD_ENCRYPTION_KEY_FALLBACKS = []
    Product.objects.update(status=Product.Status.ACTIVE)
    buyer = User.objects.create_user("buyer@example.test")
    place_order(user=buyer, lines=[OrderLine(product.plans.get(), 1)])
    page = open_panel("/admin/", width)
    expect(page.locator(".work-line")).to_have_count(2)
    actions = page.locator(".work-line").evaluate_all("""rows => rows.map(row => {
        const box = part => row.querySelector(part).getBoundingClientRect();
        const [text, action] = [box('.work-line__text'), box('.work-line__go')];
        return [Math.round(action.right), Math.abs(action.top - text.top) < 12];
    })""")
    assert actions == [[actions[0][0], True]] * 2


def test_the_side_menu_shows_the_page_it_is_on_above_its_fading_end(open_panel):
    """On a low window the current page's row was cut through or out of sight."""
    page = open_panel(reverse("admin:notifications_messaging_status"), 1440, 700)
    menu = page.locator("#nav-sidebar-apps")
    # The list moves a frame after it first has a height.
    expect(menu).not_to_have_js_property("scrollTop", 0)
    above, below, first = menu.evaluate("""list => {
        const {top, bottom} = list.getBoundingClientRect();
        const row = list.querySelector('a[aria-current="page"]').getBoundingClientRect();
        const seen = [...list.querySelectorAll('h2, li')]
            .map(part => part.getBoundingClientRect()).find(box => box.bottom > top + 1);
        return [row.top - top, bottom - row.bottom, seen.top - top];
    }""")
    # The first row is whole; near the list's end there may be room above it.
    assert above >= 0 and below >= 32 and -1 <= first < 38


def test_the_last_page_of_the_side_menu_is_shown_above_the_fading_end_too(open_panel):
    page = open_panel(reverse("admin:orders_credentialaccesslog_changelist"), 1440, 900)
    menu = page.locator("#nav-sidebar-apps")
    expect(menu).not_to_have_js_property("scrollTop", 0)
    below = menu.evaluate("""list => list.getBoundingClientRect().bottom
        - list.querySelector('a[aria-current="page"]').getBoundingClientRect().bottom""")
    assert below >= 32


def test_the_phone_menu_holds_the_page_and_gives_it_back(open_panel):
    """The open menu had nothing under it: a press beside it reached the button below, Escape
    did nothing, and Tab went on through the page nobody could see."""
    page = open_panel("/admin/", 390)
    scrim, menu = page.locator(".panel-scrim"), page.locator("#nav-sidebar")
    toggle = page.get_by_role("button", name="منو", exact=True)
    expect(scrim).to_be_hidden()
    expect(toggle).to_have_attribute("aria-expanded", "false")

    toggle.focus()
    page.keyboard.press("Enter")
    expect(menu).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    page.wait_for_function("document.activeElement.closest('#nav-sidebar')")
    for _ in range(40):
        page.keyboard.press("Tab")
        assert page.evaluate(
            "!document.activeElement.closest('#main')"
        ), "Tab went into the page behind the menu"

    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()
    expect(toggle).to_be_focused()
    expect(toggle).to_have_attribute("aria-expanded", "false")

    toggle.click()
    expect(scrim).to_be_visible()
    before = page.url
    page.mouse.click(20, 400)
    expect(menu).to_be_hidden()
    assert page.url == before


def test_a_wide_page_is_never_under_the_menus_backdrop(open_panel):
    page = open_panel("/admin/", 1440)
    expect(page.locator("#nav-sidebar")).to_be_visible()
    expect(page.locator(".panel-scrim")).to_be_hidden()
    assert not page.evaluate("document.querySelector('#main').inert")

    # Opened as a drawer, then the window is widened: the page is free again.
    narrow = open_panel("/admin/", 1000)
    narrow.get_by_role("button", name="منو", exact=True).click()
    expect(narrow.locator(".panel-scrim")).to_be_visible()
    narrow.set_viewport_size({"width": 1440, "height": 900})
    expect(narrow.locator(".panel-scrim")).to_be_hidden()
    narrow.wait_for_function("!document.querySelector('#main').inert")


@pytest.mark.parametrize("width", [390, 1440])
def test_the_first_tab_skips_the_menu(open_panel, product, width):
    """Twenty-nine presses of Tab stood between the address bar and the first order."""
    page = open_panel("/admin/catalog/product/", width)
    assert page.locator("main").count() == 1
    page.keyboard.press("Tab")
    skip = page.locator(".panel-skip")
    expect(skip).to_be_focused()
    expect(skip).to_be_in_viewport()
    page.keyboard.press("Enter")
    page.keyboard.press("Tab")
    assert page.evaluate("!!document.activeElement.closest('#content')")


def test_every_field_is_large_enough_that_a_phone_does_not_zoom(open_panel, product):
    """iOS zooms into a field whose text is under 16px and never zooms back out."""
    plan = product.plans.first()
    for path in (
        "/admin/catalog/product/",
        f"/admin/catalog/product/{product.pk}/change/",
        f"/admin/catalog/plan/{plan.pk}/change/",
        "/admin/orders/order/?tab=all",
        "/admin/orders/order/support/",
        "/admin/orders/discountcode/add/",
    ):
        page = open_panel(path, 390)
        found = page.evaluate("""() => {
            const fields = [...document.querySelectorAll('#main :is(input,select,textarea)')].filter(
                e => !['hidden', 'checkbox', 'radio', 'submit', 'file', 'color'].includes(e.type));
            return [fields.length, fields.filter(e => parseFloat(getComputedStyle(e).fontSize) < 16)
                .map(e => e.name || e.id), document.documentElement.scrollWidth];
        }""")
        assert found[0] and not found[1], (path, found)
        assert found[2] <= 390, path
        page.context.close()


def test_a_select_has_one_arrow_at_its_end(open_panel, product):
    page = open_panel(f"/admin/catalog/product/{product.pk}/change/")
    looks = page.evaluate("""() => [...document.querySelectorAll('#content select:not([multiple])')]
        .filter(e => e.checkVisibility()).map(e => {
            const style = getComputedStyle(e);
            const glyph = e.parentElement.querySelector(':scope > select + .material-symbols-outlined');
            return [style.backgroundImage.startsWith('url('), style.backgroundPositionX,
                style.paddingInlineEnd, !!glyph && glyph.checkVisibility()];
        })""")
    assert looks and {tuple(look) for look in looks} == {(True, looks[0][1], "36px", False)}
    # The start of the box in a page read from the right is its right: the arrow is on the left.
    assert looks[0][1] == "12px"


@pytest.mark.parametrize("width", [390, 1440])
def test_every_page_can_be_read_with_no_script(browser, live_server, client, product, width):
    """Unfold hides the whole page until its script runs; most pages stayed blank without it."""
    operator = User.objects.create_superuser("noscript@example.test")
    client.force_login(operator)
    context = browser.new_context(
        viewport={"width": width, "height": 900}, java_script_enabled=False
    )
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        for path in (
            "/admin/",
            f"/admin/catalog/product/{product.pk}/change/",
            "/admin/orders/discountcode/add/",
            "/admin/orders/order/holiday/",
            "/admin/orders/order/reconciliation/",
            "/admin/catalog/product/suppliers/",
        ):
            page.goto(live_server.url + path)
            expect(page.locator("#content")).to_be_visible()
            menu = page.locator("#nav-sidebar")
            if width == 1440:
                expect(menu).to_be_visible()
            else:
                expect(menu).to_be_hidden()
            expect(page.locator(".panel-scrim")).to_be_hidden()
    finally:
        context.close()


def test_a_touch_screen_is_not_told_about_keys(browser, live_server, client, product):
    operator = User.objects.create_superuser("touch@example.test")
    client.force_login(operator)
    context = browser.new_context(
        viewport={"width": 390, "height": 800}, has_touch=True, is_mobile=True
    )
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        page.goto(live_server.url + "/admin/")
        page.get_by_role("button", name="منو", exact=True).tap()
        search = page.locator("#nav-sidebar .panel-search-trigger")
        expect(search).to_be_visible()
        expect(page.locator("#nav-sidebar .panel-key-hint")).to_be_hidden()
        search.tap()
        expect(page.locator("#search-input-command")).to_be_visible()
        for hint in page.locator(".panel-key-hint").all():
            expect(hint).to_be_hidden()
        page.locator("#search-input-command").fill("Claude")
        expect(page.locator("#command-results-note")).to_contain_text("نتیجه")
    finally:
        context.close()

    desk = open_page_with_keys(browser, live_server, client)
    expect(desk.locator("#nav-sidebar .panel-key-hint")).to_be_visible()
    desk.context.close()


def open_page_with_keys(browser, live_server, client):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    page.goto(live_server.url + "/admin/")
    return page


def test_enter_in_the_search_opens_the_first_result(open_panel, product):
    """A whole number or name and Enter did nothing until an arrow key had marked a row."""
    page = open_panel("/admin/")
    page.keyboard.press("Control+k")
    search = page.locator("#search-input-command")
    search.fill("Claude")
    first = page.locator("#command-results-list a").first
    expect(first).to_be_visible()
    wanted = first.get_attribute("href")
    assert wanted == reverse("admin:catalog_product_change", args=[product.pk])
    # What stands there answers an older question: Enter must not open it.
    page.route("**/admin/search/**", lambda route: None)
    search.fill("Claude Pro یک")
    search.press("Enter")
    assert page.url.endswith("/admin/")
    page.unroute("**/admin/search/**")
    search.fill("Claude")
    page.wait_for_function(
        "document.querySelector('#command-results-list')?.dataset.term === 'Claude'"
    )
    search.press("Enter")
    page.wait_for_url(f"**{wanted}")


def test_a_search_that_finds_nothing_says_what_to_type_and_enter_does_nothing(open_panel):
    """Enter went to the row that says so, which has no link, and threw an error."""
    page = open_panel("/admin/")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.keyboard.press("Control+k")
    search = page.locator("#search-input-command")
    search.fill("zzzzنیست")
    answer = page.locator("#command-results-list")
    expect(answer).to_contain_text("شماره‌ی سفارش")
    search.press("Enter")
    search.press("ArrowDown")
    search.press("Enter")
    # Alpine throws what went wrong in a handler a moment after it.
    page.wait_for_timeout(100)
    assert page.url.endswith("/admin/") and not errors, errors


def test_a_window_that_narrows_leaves_the_focus_where_the_operator_types(open_panel):
    """A tablet turned upright opened and shut the drawer in one breath, and the focus went to
    the menu button."""
    page = open_panel("/admin/orders/order/", 1440)
    page.locator("#searchbar").focus()
    page.set_viewport_size({"width": 900, "height": 1200})
    expect(page.locator("#nav-sidebar")).to_be_hidden()
    page.wait_for_timeout(400)
    expect(page.locator("#searchbar")).to_be_focused()
    page.locator(".panel-menu-toggle").click()
    expect(page.locator(".panel-drawer-close")).to_be_focused()
    page.set_viewport_size({"width": 1440, "height": 800})
    expect(page.locator("#main")).not_to_have_attribute("inert", "")
    expect(page.locator(".panel-scrim")).to_be_hidden()
