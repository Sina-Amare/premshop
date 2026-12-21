"""Browser checks for the owner-only supplier catalog panel: XSS safety in the real
Unfold shell, exact BigInt USDT-to-toman parity, LAN HTTP ID selection, and responsive
layouts at 320px, 390px, and 1440px across light and dark modes."""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.catalog.models import SupplierSnapshot
from apps.catalog.tests.test_admin_browser import open_panel as open_panel

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def _detail_url(key: str = "primary") -> str:
    return reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": key})


def _seed_snapshot(*, rate: Decimal | None = None) -> SupplierSnapshot:
    long_url = "https://supplier.example/" + "segment/" * 24 + "very-long-unbroken-token"
    return SupplierSnapshot.objects.create(
        key="primary",
        display_name="Example Bot Supplier",
        kind=SupplierSnapshot.Kind.TELEGRAM_BOT,
        handle="@example_supplier_bot",
        external_id="100200300",
        language="EN",
        notes="Automated supplier catalog.",
        usdt_rate_toman=rate,
        currency="USD",
        source_lang="en",
        item_count=3,
        fetched_at=timezone.now(),
        items=[
            {
                "product_id": "item-rounding-29",
                "source_index": 0,
                "name": "ChatGPT Plus 1 Month (28D warranty)",
                "description": (
                    "- Warranty: 1 month\n" "- No warranty for add-on tools\n" f"- Docs: {long_url}"
                ),
                "product_type": "account",
                "price_amount": "0.29",
                "price_currency": "USD",
                "stock_status": "in_stock",
                "available": 42,
                "sold": 1200,
                "promotions": [{"type": "bulk_discount", "min_qty": 5, "percent": "3.5"}],
                "purchase_requirements": {},
            },
            {
                "product_id": "item-zero-01",
                "source_index": 1,
                "name": "Claude API 1 Day - full warranty",
                "description": "Fast daily access.",
                "product_type": "slot",
                "price_amount": "0.01",
                "price_currency": "USD",
                "stock_status": "manual",
                "available": None,
                "sold": 35,
                "promotions": [],
                "purchase_requirements": {"customer_email": True, "quantity_fixed": 1},
            },
            {
                "product_id": '<img src=x onerror="window.__xss=1">',
                "source_index": 2,
                "name": "<script>window.__xss=2</script> hostile-item",
                "description": '<img src=x onerror="window.__xss=3"><script>window.__xss=4</script>',
                "product_type": "upgrade_account",
                "price_amount": "10.01",
                "price_currency": "USD",
                "stock_status": "out_of_stock",
                "available": 0,
                "sold": 0,
                "promotions": [],
                "purchase_requirements": {"customer_accounts": True},
            },
        ],
    )


def test_directory_opens_supplier_catalog_and_escapes_hostile_profile_text(open_panel):
    snap = _seed_snapshot(rate=Decimal("50"))
    snap.display_name = "<script>window.__xss=9</script> Bot One"
    snap.notes = '<img src=x onerror="window.__xss=10"> Bio'
    snap.save(update_fields=["display_name", "notes"])

    page = open_panel(reverse("admin:catalog_product_supplier"))
    assert page.evaluate("window.__xss") is None
    card = page.locator("article.supplier-dir-card").first
    expect(card).to_contain_text("<script>window.__xss=9</script> Bot One")
    expect(card).to_contain_text("@example_supplier_bot")
    card.locator("a.supplier-btn--primary").click()
    page.wait_for_load_state("load")
    assert _detail_url() in page.url
    assert page.evaluate("window.__xss") is None
    expect(page.locator("#supplier-page-title")).to_contain_text("Bot One")


def test_hostile_supplier_text_cannot_execute_script_in_real_unfold_shell(open_panel):
    _seed_snapshot(rate=Decimal("50"))
    page = open_panel(_detail_url())

    assert page.evaluate("window.__xss") is None
    # Expand the hostile item's details and confirm literal text renders without executing.
    hostile_row = page.locator("article.supplier-item", has_text="hostile-item")
    expect(hostile_row).to_be_visible()
    hostile_row.locator("details.supplier-details summary").click()
    expect(hostile_row.locator(".supplier-desc")).to_contain_text("<script>window.__xss=4</script>")
    assert page.evaluate("window.__xss") is None


def test_live_bigint_toman_parity_and_malformed_rate_handling(open_panel):
    _seed_snapshot(rate=None)
    page = open_panel(_detail_url())

    rate_input = page.locator("#supplier-usdt-rate")
    est_29 = page.locator('[data-supplier-estimate][data-usd-price="0.29"]')
    est_01 = page.locator('[data-supplier-estimate][data-usd-price="0.01"]')

    # Typing 50 verifies exact $0.29 * 50 = 15 (not 14 from binary float drift).
    rate_input.fill("50")
    expect(est_29).to_have_text("۱۵ تومان")

    # Typing 10 reproduces $0.01 * 10 = 0 تومان (never "رایگان").
    rate_input.fill("10")
    expect(est_01).to_have_text("۰ تومان")
    assert "رایگان" not in est_01.inner_text()

    # Malformed grouping (1,5) and internal spaces (1 5) must both be rejected.
    for bad_input in ("1,5", "1 5"):
        rate_input.fill(bad_input)
        expect(rate_input).to_have_attribute("aria-invalid", "true")
        assert "۴" not in est_29.inner_text()

    # Submitting an invalid rate shows the server error; correcting it clears that notice and restores helper text.
    page.locator('button[name="action"][value="save_rate"]').click()
    page.wait_for_load_state("load")
    server_err = page.locator("[data-rate-server-error]")
    expect(server_err).to_be_visible()
    rate_input = page.locator("#supplier-usdt-rate")
    est_29 = page.locator('[data-supplier-estimate][data-usd-price="0.29"]')
    rate_input.fill("۵۰")
    expect(server_err).to_be_hidden()
    expect(page.locator("[data-rate-status]")).not_to_contain_text("فقط با عدد صحیح")
    expect(est_29).to_have_text("۱۵ تومان")
    page.locator('button[name="action"][value="save_rate"]').click()
    page.wait_for_load_state("load")
    expect(page.locator('[data-supplier-estimate][data-usd-price="0.29"]')).to_have_text("۱۵ تومان")


@pytest.mark.parametrize("width", [320, 390, 1440])
@pytest.mark.parametrize("dark", [False, True])
def test_responsive_layout_has_no_horizontal_overflow_and_meets_touch_floor(
    open_panel, width: int, dark: bool
):
    _seed_snapshot(rate=Decimal("92000"))
    dir_page = open_panel(reverse("admin:catalog_product_supplier"), width=width)
    if dark:
        dir_page.evaluate("() => document.documentElement.classList.add('dark')")
    dir_overflow = dir_page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert (
        dir_overflow <= 1
    ), f"directory overflow of {dir_overflow}px at width={width}, dark={dark}"

    page = open_panel(_detail_url(), width=width)
    if dark:
        page.evaluate("() => document.documentElement.classList.add('dark')")

    first_details = page.locator("details.supplier-details").first
    summary = first_details.locator("summary")
    summary.click()
    expect(first_details.locator("code.supplier-id")).to_be_visible()

    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1, f"horizontal overflow of {overflow}px at width={width}, dark={dark}"

    if width <= 390:
        for selector in (
            ".supplier-section-pill",
            "details.supplier-details > summary",
            "[data-supplier-copy]",
        ):
            loc = page.locator(selector).first
            if loc.is_visible():
                box = loc.bounding_box()
                assert (
                    box is not None and box["height"] >= 44
                ), f"{selector} height {box} below 44px floor at width={width}"


def test_lan_http_without_clipboard_hides_copy_button_and_keeps_manual_id_selection(
    browser, live_server
):
    from django.test import Client

    from apps.accounts.models import User
    from apps.core.tests.test_panel_session import browser_cookies

    _seed_snapshot(rate=Decimal("92000"))
    operator = User.objects.create_superuser("operator-lan@example.test")
    client = Client()
    client.force_login(operator)

    context = browser.new_context(viewport={"width": 390, "height": 844})
    try:
        context.add_cookies(browser_cookies(client, live_server.url))
        # Define navigator.clipboard as unavailable BEFORE navigation / DOMContentLoaded.
        context.add_init_script(
            "Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });"
        )
        page = context.new_page()
        page.goto(live_server.url + _detail_url())

        first_details = page.locator("details.supplier-details").first
        first_details.locator("summary").click()
        code = first_details.locator("code.supplier-id")
        expect(code).to_be_visible()
        expect(first_details.locator("[data-supplier-copy]")).to_be_hidden()

        # Verify manual selection selects the full ID cleanly.
        selected = code.evaluate("""(el) => {
                const range = document.createRange();
                range.selectNodeContents(el);
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(range);
                return sel.toString();
            }""")
        assert selected == "item-rounding-29"
        assert code.evaluate("(el) => getComputedStyle(el).userSelect") == "all"
    finally:
        context.close()


def test_cooldown_and_drop_confirm_buttons_unlock_automatically_without_reload(
    open_panel, settings
):
    settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
    settings.SUPPLIER_API_KEY = "valid-secret"
    snap = _seed_snapshot(rate=Decimal("90000"))
    recent = timezone.now() - datetime.timedelta(seconds=18)
    snap.last_attempted_at = recent
    snap.last_error_code = "suspicious_drop"
    snap.last_error_at = recent
    snap.save(update_fields=["last_attempted_at", "last_error_code", "last_error_at"])

    page = open_panel(_detail_url())
    refresh_btn = page.locator('form.supplier-refresh-form button[value="refresh"]')
    confirm_btn = page.locator('form.supplier-drop-confirm button[value="refresh"]')
    expect(refresh_btn).to_be_disabled()
    expect(confirm_btn).to_be_disabled()

    # Without reloading the page, both buttons unlock once the 2-second remaining cooldown ends.
    expect(refresh_btn).to_be_enabled(timeout=4500)
    expect(confirm_btn).to_be_enabled(timeout=4500)


def test_instant_client_filtering_sorting_and_section_switching_without_page_reload(open_panel):
    _seed_snapshot(rate=Decimal("90000"))
    page = open_panel(_detail_url())
    page.evaluate("() => { window.__noReloadToken = 42; }")

    # Section pill click filters immediately without reloading the document.
    page.locator('[data-section-pill="ai_api_credits"]').click()
    expect(page.locator("article.supplier-item:visible")).to_have_count(1)
    expect(page.locator("article.supplier-item:visible")).to_contain_text("Claude API")
    assert page.evaluate("window.__noReloadToken") == 42
    assert "section=ai_api_credits" in page.url

    # Return to all sections and live-search as user types.
    page.locator('[data-section-pill="all"]').click()
    expect(page.locator("article.supplier-item:visible")).to_have_count(3)
    page.locator("#supplier-q").fill("hostile")
    expect(page.locator("article.supplier-item:visible")).to_have_count(1)
    expect(page.locator("article.supplier-item:visible")).to_contain_text("hostile-item")
    assert page.evaluate("window.__noReloadToken") == 42

    # Warranty 28+ filter works instantly and includes conditional 28D offers.
    page.locator("#supplier-q").fill("")
    page.locator("#supplier-warranty").select_option("days_28_plus")
    expect(page.locator("article.supplier-item:visible")).to_have_count(1)
    expect(page.locator("article.supplier-item:visible")).to_contain_text("ChatGPT Plus")
    assert page.evaluate("window.__noReloadToken") == 42

    # Reset clears all active filters without a page reload.
    page.locator("[data-supplier-reset]").first.click()
    expect(page.locator("article.supplier-item:visible")).to_have_count(3)
    assert page.evaluate("window.__noReloadToken") == 42

    # Polite live status region announces match and zero-match updates while focus stays on search.
    status = page.locator("[data-supplier-results-count]")
    expect(status).to_have_attribute("role", "status")
    expect(status).to_have_attribute("aria-live", "polite")
    search = page.locator("#supplier-q")
    search.focus()
    search.fill("zzz-no-match")
    expect(page.locator("article.supplier-item:visible")).to_have_count(0)
    expect(page.locator("[data-supplier-empty-filter]")).to_be_visible()
    expect(status).to_contain_text("۰")
    assert (
        page.evaluate("() => document.activeElement && document.activeElement.id") == "supplier-q"
    )


def test_instant_search_and_name_sort_match_server_reload_on_unicode_folding(open_panel):
    SupplierSnapshot.objects.create(
        key="primary",
        display_name="Unicode Parity Bot",
        currency="USD",
        item_count=2,
        fetched_at=timezone.now(),
        items=[
            {
                "product_id": "u-strasz",
                "source_index": 0,
                "name": "Strasz Plan",
                "description": "Item A",
                "product_type": "account",
                "price_amount": "5",
                "price_currency": "USD",
                "stock_status": "in_stock",
                "available": 2,
                "sold": 1,
                "promotions": [],
                "purchase_requirements": {},
            },
            {
                "product_id": "u-strasse",
                "source_index": 1,
                "name": "Stra\u00dfe Plan",
                "description": "Item B",
                "product_type": "account",
                "price_amount": "6",
                "price_currency": "USD",
                "stock_status": "in_stock",
                "available": 2,
                "sold": 1,
                "promotions": [],
                "purchase_requirements": {},
            },
        ],
    )
    page = open_panel(_detail_url())

    # Searching "strasse" must match "Straße" both live AND after reloading the synced URL.
    page.locator("#supplier-q").fill("strasse")
    expect(page.locator("article.supplier-item:visible")).to_have_count(1)
    live_ids = page.locator("article.supplier-item:visible").evaluate_all(
        "(els) => els.map((e) => e.dataset.id)"
    )
    assert live_ids == ["u-strasse"]

    page.reload(wait_until="load")
    reloaded_ids = page.locator("article.supplier-item:visible").evaluate_all(
        "(els) => els.map((e) => e.dataset.id)"
    )
    assert reloaded_ids == live_ids

    # Name sort order must agree between instant JS and server reload.
    page = open_panel(_detail_url())
    page.locator("#supplier-sort").select_option("name")
    live_order = page.locator("article.supplier-item:visible").evaluate_all(
        "(els) => els.map((e) => e.dataset.id)"
    )
    assert live_order == ["u-strasse", "u-strasz"]

    page.reload(wait_until="load")
    reloaded_order = page.locator("article.supplier-item:visible").evaluate_all(
        "(els) => els.map((e) => e.dataset.id)"
    )
    assert reloaded_order == live_order


def test_filtered_deep_link_does_not_auto_navigate_on_keyboard_select(open_panel):
    _seed_snapshot(rate=Decimal("90000"))
    page = open_panel(f"{_detail_url()}?section=chatgpt")
    page.evaluate("() => { window.__deepLinkMarker = 77; }")

    # Typing draft search text and using ArrowDown on a select must NOT navigate away.
    page.locator("#supplier-q").fill("draft")
    stock_select = page.locator("#supplier-stock")
    stock_select.focus()
    stock_select.press("ArrowDown")
    page.wait_for_timeout(150)
    assert page.evaluate("window.__deepLinkMarker") == 77
    assert (
        page.evaluate("() => document.activeElement && document.activeElement.id")
        == "supplier-stock"
    )

    # Submitting via the explicit Apply Filters button navigates cleanly.
    page.locator("button.supplier-filter-submit").click()
    page.wait_for_load_state("load")
    assert "q=draft" in page.url
    assert "stock=" in page.url


def test_english_drop_confirmation_warning_has_no_overflow_at_320px(browser, live_server, settings):
    from django.test import Client

    from apps.accounts.models import User
    from apps.core.tests.test_panel_session import browser_cookies

    settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
    settings.SUPPLIER_API_KEY = "valid-secret"
    snap = _seed_snapshot(rate=Decimal("90000"))
    snap.last_error_code = "suspicious_drop"
    snap.last_error_at = timezone.now() - datetime.timedelta(seconds=30)
    snap.save(update_fields=["last_error_code", "last_error_at"])

    operator = User.objects.create_superuser("operator-en320@example.test")
    client = Client()
    client.force_login(operator)
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"

    context = browser.new_context(viewport={"width": 320, "height": 844})
    try:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.goto(live_server.url + _detail_url())
        confirm_btn = page.locator('form.supplier-drop-confirm button[value="refresh"]')
        expect(confirm_btn).to_be_visible()
        overflow = page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert overflow <= 1, f"English drop warning overflowed by {overflow}px at 320px"
    finally:
        context.close()


def test_long_search_clamps_by_unicode_code_points_matching_server_reload(
    live_server,
    browser,
):
    """Queries over 120 code points clamp identically in Chromium and Django before reload."""
    from urllib.parse import parse_qs, urlparse

    from django.test import Client

    from apps.accounts.models import User
    from apps.catalog.models import SupplierSnapshot
    from apps.core.tests.test_panel_session import browser_cookies

    ascii_120 = "a" * 120
    astral_120 = ("b" * 119) + "\U0001f680"  # 120 code points, 121 UTF-16 code units
    SupplierSnapshot.objects.create(
        key="primary",
        currency="USD",
        item_count=2,
        fetched_at=timezone.now(),
        items=[
            {
                "product_id": "long-ascii",
                "source_index": 0,
                "name": f"Plan {ascii_120}",
                "description": "",
                "product_type": "account",
                "price_amount": "5.00",
                "price_currency": "USD",
                "stock_status": "in_stock",
                "available": 2,
                "sold": 1,
                "promotions": [],
                "purchase_requirements": {},
            },
            {
                "product_id": "long-astral",
                "source_index": 1,
                "name": f"Plan {astral_120}",
                "description": "",
                "product_type": "account",
                "price_amount": "6.00",
                "price_currency": "USD",
                "stock_status": "in_stock",
                "available": 2,
                "sold": 1,
                "promotions": [],
                "purchase_requirements": {},
            },
        ],
    )
    operator = User.objects.create_superuser("operator-longq@example.test")
    client = Client()
    client.force_login(operator)

    context = browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.goto(live_server.url + _detail_url())

        # 121-char ASCII query: trailing 'z' must be dropped before matching and URL sync.
        page.fill("#supplier-q", ascii_120 + "z")
        expect(page.locator('article.supplier-item[data-id="long-ascii"]')).to_be_visible()
        expect(page.locator('article.supplier-item[data-id="long-astral"]')).to_be_hidden()
        assert parse_qs(urlparse(page.url).query).get("q") == [ascii_120]

        page.reload()
        expect(page.locator('article.supplier-item[data-id="long-ascii"]')).to_be_visible()
        expect(page.locator('article.supplier-item[data-id="long-astral"]')).to_be_hidden()

        # 121-codepoint query containing a non-BMP emoji (122 UTF-16 units) must keep all
        # 120 code points intact, including the emoji at index 119.
        page.goto(live_server.url + _detail_url())
        page.fill("#supplier-q", astral_120 + "z")
        expect(page.locator('article.supplier-item[data-id="long-astral"]')).to_be_visible()
        expect(page.locator('article.supplier-item[data-id="long-ascii"]')).to_be_hidden()
        assert parse_qs(urlparse(page.url).query).get("q") == [astral_120]

        page.reload()
        expect(page.locator('article.supplier-item[data-id="long-astral"]')).to_be_visible()
        expect(page.locator('article.supplier-item[data-id="long-ascii"]')).to_be_hidden()

        # Trailing spaces exposed after clamping at 120 code points are trimmed identically.
        padded_118 = ("a" * 118) + (" " * 10) + "z"
        page.goto(live_server.url + _detail_url())
        page.fill("#supplier-q", padded_118)
        assert parse_qs(urlparse(page.url).query).get("q") == ["a" * 118]
        expect(page.locator('article.supplier-item[data-id="long-ascii"]')).to_be_visible()
        page.reload()
        expect(page.locator('article.supplier-item[data-id="long-ascii"]')).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("lang", ["fa", "en"])
def test_multi_supplier_offers_and_changes_responsive(
    browser, live_server, settings, width: int, lang: str
):
    from django.test import Client

    from apps.accounts.models import User
    from apps.catalog import supplier_feed
    from apps.catalog.models import SupplierItem, SupplierItemChange
    from apps.core.tests.test_panel_session import browser_cookies

    now = timezone.now()
    supplier_feed.save_shared_usdt_rate(95_000)
    fresh = SupplierSnapshot.objects.create(
        key="primary",
        display_name="Shop One",
        currency="USD",
        item_count=1,
        fetched_at=now,
        items_synced_at=now,
    )
    unverified = SupplierSnapshot.objects.create(
        key="shop-two",
        display_name="Shop Two",
        currency="USDT",
        item_count=2,
        fetched_at=now - datetime.timedelta(minutes=20),
        items_synced_at=now - datetime.timedelta(minutes=20),
        last_error_code="upstream_error",
        last_error_at=now - datetime.timedelta(minutes=2),
    )
    SupplierItem.objects.create(
        supplier=fresh,
        product_id="p-fresh",
        name="ChatGPT Fresh Offer",
        search_text="chatgpt fresh offer p-fresh",
        product_type="account",
        price_amount=Decimal("5.00"),
        price_currency="USD",
        usd_equivalent_price=Decimal("5.00"),
        stock_status="in_stock",
        available=10,
        section_key="chatgpt",
        warranty_bucket="days_28_plus",
        warranty_min_days=28,
    )
    SupplierItem.objects.create(
        supplier=unverified,
        product_id="p-unv",
        name="ChatGPT Unverified Offer",
        search_text="chatgpt unverified offer p-unv",
        product_type="account",
        price_amount=Decimal("3.00"),
        price_currency="USDT",
        usd_equivalent_price=Decimal("3.00"),
        stock_status="in_stock",
        available=4,
        section_key="chatgpt",
        warranty_bucket="unknown",
    )
    SupplierItem.objects.create(
        supplier=unverified,
        product_id="p-vnd",
        name="ChatGPT Local Offer",
        search_text="chatgpt local offer p-vnd",
        product_type="account",
        price_amount=Decimal("100000"),
        price_currency="VND",
        usd_equivalent_price=None,
        stock_status="in_stock",
        available=2,
        section_key="chatgpt",
        warranty_bucket="unknown",
    )
    SupplierItemChange.objects.create(
        supplier=fresh,
        product_id="p-fresh",
        item_name="ChatGPT Fresh Offer",
        section_key="chatgpt",
        kind=SupplierItemChange.Kind.PRICE_DROP,
        old_price_amount=Decimal("6.00"),
        new_price_amount=Decimal("5.00"),
        old_currency="USD",
        new_currency="USD",
        detected_at=now,
    )

    operator = User.objects.create_superuser(f"op-multi-{lang}-{width}@example.test")
    client = Client()
    client.force_login(operator)
    if lang == "en":
        client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"

    context = browser.new_context(viewport={"width": width, "height": 844})
    try:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()

        page.goto(live_server.url + reverse("admin:catalog_product_supplier_offers"))
        rows = page.locator("article.supplier-item")
        expect(rows).to_have_count(3)
        # Fresh $5 must outrank unverified $3, and VND-only must not carry a Toman estimate node.
        titles = rows.locator("h3.supplier-item__name").all_inner_texts()
        assert titles == [
            "ChatGPT Fresh Offer",
            "ChatGPT Unverified Offer",
            "ChatGPT Local Offer",
        ]
        assert rows.nth(2).locator("[data-supplier-estimate]").count() == 0
        expected_unverified = (
            "Unverified (last refresh failed)"
            if lang == "en"
            else "تأییدنشده (خطای آخرین بروزرسانی)"
        )
        expect(rows.nth(1)).to_contain_text(expected_unverified)
        overflow_offers = page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert overflow_offers <= 1, f"offers overflow {overflow_offers}px ({width}, {lang})"

        page.goto(live_server.url + reverse("admin:catalog_product_supplier_changes"))
        expect(page.locator("article.supplier-change-row")).to_have_count(1)
        overflow_changes = page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert overflow_changes <= 1, f"changes overflow {overflow_changes}px ({width}, {lang})"
        if width <= 390:
            box = page.locator(".supplier-tab").first.bounding_box()
            assert box is not None and box["height"] >= 44
    finally:
        context.close()


def test_instant_and_paginated_sort_parity_across_nfc_names_and_sections(open_panel, monkeypatch):
    from apps.catalog import supplier_admin
    from apps.catalog.models import SupplierItem

    now = timezone.now()
    snap = SupplierSnapshot.objects.create(
        key="primary",
        display_name="Parity Shop",
        currency="USD",
        item_count=6,
        fetched_at=now,
        items_synced_at=now,
    )
    rows = [
        ("nfd-first", 0, "ChatGPT Cafe\u0301", "9.00", "chatgpt"),
        ("nfc-second", 1, "ChatGPT Caf\u00e9", "2.00", "chatgpt"),
        ("turkish-dot-i", 2, "\u0130stanbul Claude", "5.00", "claude"),
        ("accent-e", 3, "\u00c9clair Claude", "4.00", "claude"),
        (
            "greek-upper",
            4,
            "\u039f\u0394\u03a5\u03a3\u03a3\u0395\u03a5\u03a3 Tool",
            "1.00",
            "other",
        ),
        (
            "greek-final",
            5,
            "\u03bf\u03b4\u03c5\u03c3\u03c3\u03b5\u03c5\u03c2 Tool",
            "3.00",
            "other",
        ),
    ]
    for pid, idx, name, price, sec in rows:
        SupplierItem.objects.create(
            supplier=snap,
            product_id=pid,
            source_index=idx,
            name=name,
            search_text=f"{name.lower()} {pid}",
            product_type="account",
            price_amount=Decimal(price),
            price_currency="USD",
            usd_equivalent_price=Decimal(price),
            stock_status="in_stock",
            available=3,
            section_key=sec,
        )

    # 1. Instant mode: check NFC, Turkish dotted I, Greek final sigma, and section price_asc order.
    page = open_panel(_detail_url())
    page.locator("#supplier-sort").select_option("name")
    instant_name = page.locator("article.supplier-item:visible").evaluate_all(
        "(els) => els.map((e) => e.dataset.id)"
    )
    assert instant_name == [
        "nfd-first",
        "nfc-second",
        "turkish-dot-i",
        "accent-e",
        "greek-upper",
        "greek-final",
    ]

    page.locator("#supplier-sort").select_option("price_asc")
    instant_price = page.locator("article.supplier-item:visible").evaluate_all(
        "(els) => els.map((e) => e.dataset.id)"
    )
    assert instant_price == [
        "nfc-second",
        "nfd-first",
        "accent-e",
        "turkish-dot-i",
        "greek-upper",
        "greek-final",
    ]

    # 2. Force server-paginated mode (PAGE_SIZE=2, INSTANT_FILTER_LIMIT=1) and verify exact
    #    same cross-page sequence for both `name` and `price_asc`.
    monkeypatch.setattr(supplier_admin, "INSTANT_FILTER_LIMIT", 1)
    monkeypatch.setattr(supplier_admin, "PAGE_SIZE", 2)

    for sort_key, expected in (("name", instant_name), ("price_asc", instant_price)):
        collected: list[str] = []
        for page_num in (1, 2, 3):
            p = open_panel(f"{_detail_url()}?sort={sort_key}&page={page_num}")
            collected.extend(
                p.locator("article.supplier-item:visible").evaluate_all(
                    "(els) => els.map((e) => e.dataset.id)"
                )
            )
        assert collected == expected


@pytest.mark.parametrize("width", [390, 1440])
def test_directory_32_supplier_scale_search_status_filter_and_table_toggle(
    open_panel, settings, width: int
):
    from apps.catalog.models import SupplierItem

    now = timezone.now()
    slot_keys = [f"sup{i:02d}" for i in range(1, 32)]
    settings.SUPPLIER_CONNECTIONS = {
        key: {
            "profile_key": key,
            "adapter": "flat_catalog_v1",
            "products_url": f"https://{key}.example/v1/items",
            "balance_url": "",
            "api_key": f"key-{key}",
            "auth_header": "X-API-Key",
            "auth_scheme": "header",
            "catalog_mode": "full",
        }
        for key in slot_keys
    }

    snaps: list[SupplierSnapshot] = []
    for i in range(1, 33):
        key = f"sup{i:02d}" if i <= 31 else "manual32"
        if i <= 28:
            fetched = now - datetime.timedelta(minutes=i)
            err = ""
        elif i <= 30:
            fetched = now - datetime.timedelta(minutes=5)
            err = "upstream_error"
        elif i == 31:
            fetched = now - datetime.timedelta(hours=10)
            err = ""
        else:
            fetched = None
            err = ""
        snaps.append(
            SupplierSnapshot(
                key=key,
                display_name=f"Vendor {i:02d}",
                handle=f"@vendor_{i:02d}_bot",
                currency="USD" if i % 2 else "VND",
                item_count=1 if i <= 28 else 0,
                fetched_at=fetched,
                items_synced_at=fetched,
                last_error_code=err,
                last_error_at=now if err else None,
                wallet_balance_amount=(
                    Decimal("10.00") if i == 1 else (Decimal("50000") if i == 2 else None)
                ),
                wallet_balance_currency="USD" if i == 1 else ("VND" if i == 2 else ""),
                sort_order=i,
            )
        )
    created = SupplierSnapshot.objects.bulk_create(snaps)
    SupplierItem.objects.bulk_create(
        [
            SupplierItem(
                supplier=created[i],
                product_id=f"p-{i}",
                source_index=0,
                name=f"ChatGPT Plan {i}",
                search_text=f"chatgpt plan {i} p-{i}",
                product_type="account",
                price_amount=Decimal("5.00"),
                price_currency="USD",
                usd_equivalent_price=Decimal("5.00"),
                stock_status="in_stock",
                available=3,
                section_key="chatgpt",
            )
            for i in range(28)
        ]
    )

    page = open_panel(reverse("admin:catalog_product_supplier"), width=width)
    page.evaluate("() => { window.__dirToken = 99; }")
    expect(page.locator("article.supplier-dir-card:visible")).to_have_count(32)
    expect(page.locator(".supplier-stat-wallet")).to_contain_text("$10.00")
    expect(page.locator(".supplier-stat-wallet")).to_contain_text("50,000 VND")

    overflow_cards = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow_cards <= 1, f"directory cards overflow {overflow_cards}px at width={width}"

    # Instant search filters without reloading.
    page.locator("#supplier-dir-q").fill("vendor_17")
    expect(page.locator("article.supplier-dir-card:visible")).to_have_count(1)
    assert page.evaluate("window.__dirToken") == 99

    # Status pill filters attention rows cleanly.
    page.locator("#supplier-dir-q").fill("")
    page.locator('[data-dir-status="attention"]').click()
    expect(page.locator("article.supplier-dir-card:visible")).to_have_count(2)
    page.locator('[data-dir-status="all"]').click()
    expect(page.locator("article.supplier-dir-card:visible")).to_have_count(32)

    # Toggle to Compact Table view, check 0px page overflow, and verify localStorage persistence.
    page.locator('[data-dir-view="table"]').click()
    expect(page.locator("[data-dir-table-wrap]")).to_be_visible()
    expect(page.locator("[data-dir-cards]")).to_be_hidden()
    expect(page.locator("tr[data-dir-row]:visible")).to_have_count(32)
    overflow_table = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow_table <= 1, f"directory table overflow {overflow_table}px at width={width}"

    page.reload(wait_until="load")
    expect(page.locator("[data-dir-table-wrap]")).to_be_visible()
    page.locator('[data-dir-view="cards"]').click()
    expect(page.locator("[data-dir-cards]")).to_be_visible()


@pytest.mark.parametrize("width", [390, 1440])
def test_offers_and_changes_searchable_picker_and_pre_pagination_filters(open_panel, width: int):
    from apps.catalog.models import SupplierItem, SupplierItemChange

    now = timezone.now()
    snaps = SupplierSnapshot.objects.bulk_create(
        [
            SupplierSnapshot(
                key=f"pick{i:02d}",
                display_name=f"Picker Shop {i:02d}",
                handle=f"@pick_{i:02d}_bot",
                currency="USD",
                item_count=1 if i <= 2 else 0,
                fetched_at=now if i == 1 else now - datetime.timedelta(hours=10),
                items_synced_at=now if i == 1 else now - datetime.timedelta(hours=10),
                sort_order=i,
            )
            for i in range(1, 16)
        ]
    )
    SupplierItem.objects.bulk_create(
        [
            SupplierItem(
                supplier=snaps[0],
                product_id="fresh-6",
                source_index=0,
                name="ChatGPT Plus Fresh",
                search_text="chatgpt plus fresh fresh-6",
                product_type="account",
                price_amount=Decimal("6.00"),
                price_currency="USD",
                usd_equivalent_price=Decimal("6.00"),
                stock_status="in_stock",
                available=5,
                section_key="chatgpt",
            ),
            SupplierItem(
                supplier=snaps[0],
                product_id="fresh-40",
                source_index=1,
                name="Claude Max Expensive",
                search_text="claude max expensive fresh-40",
                product_type="account",
                price_amount=Decimal("40.00"),
                price_currency="USD",
                usd_equivalent_price=Decimal("40.00"),
                stock_status="in_stock",
                available=2,
                section_key="claude",
            ),
            SupplierItem(
                supplier=snaps[1],
                product_id="stale-5",
                source_index=0,
                name="ChatGPT Plus Stale",
                search_text="chatgpt plus stale stale-5",
                product_type="account",
                price_amount=Decimal("5.00"),
                price_currency="USD",
                usd_equivalent_price=Decimal("5.00"),
                stock_status="in_stock",
                available=3,
                section_key="chatgpt",
            ),
        ]
    )
    SupplierItemChange.objects.create(
        supplier=snaps[0],
        product_id="fresh-6",
        item_name="ChatGPT Plus Fresh",
        section_key="chatgpt",
        kind=SupplierItemChange.Kind.PRICE_DROP,
        old_price_amount=Decimal("7.00"),
        new_price_amount=Decimal("6.00"),
        old_currency="USD",
        new_currency="USD",
        detected_at=now,
    )

    page = open_panel(reverse("admin:catalog_product_supplier_offers"), width=width)
    picker = page.locator("[data-supplier-picker]")
    expect(picker).not_to_have_attribute("open", "")
    overflow_offers = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow_offers <= 1, f"offers picker overflow {overflow_offers}px at width={width}"

    # Open picker, filter by name, select visible match, combine with USD range + fresh_only.
    picker.locator("summary").click()
    picker.locator("[data-picker-search]").fill("Picker Shop 01")
    expect(picker.locator("[data-picker-option]:visible")).to_have_count(1)
    picker.locator("[data-picker-select-all]").click()
    expect(picker.locator("[data-picker-count]")).to_contain_text("۱")

    page.locator("#supplier-currency").select_option("usd_group")
    page.locator("#supplier-min-usd").fill("4")
    page.locator("#supplier-max-usd").fill("10")
    page.locator('input[name="fresh"]').check()
    page.locator('form.supplier-filters button[type="submit"]').click()
    page.wait_for_load_state("load")

    expect(page.locator("article.supplier-item")).to_have_count(1)
    expect(page.locator("article.supplier-item")).to_contain_text("ChatGPT Plus Fresh")
    expect(page.locator(".supplier-picker__selected")).to_contain_text("Picker Shop 01")

    # Changes page also uses collapsible picker with 0px overflow.
    page = open_panel(reverse("admin:catalog_product_supplier_changes"), width=width)
    expect(page.locator("[data-supplier-picker]")).not_to_have_attribute("open", "")
    overflow_changes = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow_changes <= 1, f"changes picker overflow {overflow_changes}px at width={width}"
    if width <= 390:
        box = page.locator(".supplier-picker__summary").bounding_box()
        assert box is not None and box["height"] >= 44


def test_long_batch_progress_survives_20_minutes_completes_with_unrelated_jobs_and_recovers_errors(
    browser, live_server
):
    from django.test import Client

    from apps.accounts.models import User
    from apps.catalog.models import SupplierRefreshJob
    from apps.core.tests.test_panel_session import browser_cookies

    operator = User.objects.create_superuser("poll-op@example.test")
    client = Client()
    client.force_login(operator)

    batch_a = "a" * 32
    batch_b = "b" * 32
    sup_a = SupplierSnapshot.objects.create(key="poll_a", display_name="Poll Shop A")
    sup_other = SupplierSnapshot.objects.create(key="poll_other", display_name="Other Shop")
    job_a = SupplierRefreshJob.objects.create(
        supplier=sup_a,
        token="tok-a-1",  # noqa: S106
        batch_id=batch_a,
        status=SupplierRefreshJob.Status.RUNNING,
    )
    # Unrelated active job that remains running after batch_a finishes.
    SupplierRefreshJob.objects.create(
        supplier=sup_other,
        token="tok-other-1",  # noqa: S106
        batch_id="",
        status=SupplierRefreshJob.Status.RUNNING,
    )

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    try:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.set_default_timeout(5_000)
        page.clock.install()

        poll_count = 0
        finish_batch_a = False

        def handle_status(route):
            nonlocal poll_count
            poll_count += 1
            if not finish_batch_a:
                done = min(27, max(1, poll_count // 8))
                payload = {
                    "active_count": 2,
                    "queued_count": 1,
                    "running_count": 1,
                    "batch": {
                        "id": batch_a,
                        "total": 28,
                        "queued": 28 - done - 1,
                        "running": 1,
                        "succeeded": done,
                        "failed": 0,
                        "done": done,
                    },
                    "suppliers": [],
                }
            else:
                payload = {
                    "active_count": 1,
                    "queued_count": 0,
                    "running_count": 1,
                    "batch": {
                        "id": batch_a,
                        "total": 28,
                        "queued": 0,
                        "running": 0,
                        "succeeded": 28,
                        "failed": 0,
                        "done": 28,
                    },
                    "suppliers": [],
                }
            route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

        import json

        status_path = reverse("admin:catalog_product_supplier_status")
        page.route(f"**{status_path}*", handle_status)

        dir_url = reverse("admin:catalog_product_supplier")
        page.goto(f"{live_server.url}{dir_url}?batch={batch_a}", wait_until="load")

        # Advance 20+ virtual minutes across >=220 sequential polls (well past the old 180 / 7.5 min cap).
        start_ms = page.evaluate("() => Date.now()")
        for _ in range(600):
            page.clock.run_for(5_500)
            elapsed_ms = page.evaluate("() => Date.now()") - start_ms
            if poll_count >= 220 and elapsed_ms >= 20 * 60_000:
                break
        assert poll_count >= 220
        assert (page.evaluate("() => Date.now()") - start_ms) >= 20 * 60_000
        expect(page.locator("[data-supplier-job-banner]")).to_contain_text("۲۷")
        expect(page.locator("[data-supplier-job-banner]")).to_contain_text("۲۸")

        # Complete batch_a while unrelated job remains active: tracking must finish & strip ?batch=.
        SupplierRefreshJob.objects.filter(pk=job_a.pk).update(
            status=SupplierRefreshJob.Status.SUCCEEDED
        )
        finish_batch_a = True
        with page.expect_navigation(wait_until="load"):
            for _ in range(10):
                page.clock.run_for(6_000)
                if f"batch={batch_a}" not in page.url:
                    break
        assert f"batch={batch_a}" not in page.url

        # Now test recoverable polling error & manual retry on a new batch.
        page.unroute(f"**{status_path}*")
        job_b = SupplierRefreshJob.objects.create(
            supplier=sup_a,
            token="tok-b-1",  # noqa: S106
            batch_id=batch_b,
            status=SupplierRefreshJob.Status.RUNNING,
        )
        fail_mode = True

        def handle_flaky(route):
            if fail_mode:
                route.fulfill(status=503, body="unavailable")
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "active_count": 1,
                        "queued_count": 0,
                        "running_count": 1,
                        "batch": {
                            "id": batch_b,
                            "total": 2,
                            "queued": 0,
                            "running": 0,
                            "succeeded": 2,
                            "failed": 0,
                            "done": 2,
                        },
                        "suppliers": [],
                    }
                ),
            )

        page.route(f"**{status_path}*", handle_flaky)
        page.goto(f"{live_server.url}{dir_url}?batch={batch_b}", wait_until="load")
        retry_btn = page.locator("[data-supplier-poll-retry]")
        for _ in range(20):
            page.clock.run_for(11_000)
            if retry_btn.is_visible():
                break

        banner = page.locator("[data-supplier-job-banner]")
        expect(banner).to_have_attribute("data-tone", "attention")
        expect(banner).to_contain_text("بررسی خودکار وضعیت متوقف شد")
        expect(retry_btn).to_be_visible()

        SupplierRefreshJob.objects.filter(pk=job_b.pk).update(
            status=SupplierRefreshJob.Status.SUCCEEDED
        )
        fail_mode = False
        with page.expect_navigation(wait_until="load"):
            retry_btn.click()
        assert f"batch={batch_b}" not in page.url
    finally:
        context.close()


def test_stalled_status_poll_times_out_to_retry_and_detail_banner_tracks_own_supplier(
    browser, live_server
):
    from django.test import Client

    from apps.accounts.models import User
    from apps.catalog.models import SupplierRefreshJob
    from apps.core.tests.test_panel_session import browser_cookies

    operator = User.objects.create_superuser("stall-op@example.test")
    client = Client()
    client.force_login(operator)

    batch_id = "c" * 32
    sup = SupplierSnapshot.objects.create(key="stall_shop", display_name="Stall Shop")
    job = SupplierRefreshJob.objects.create(
        supplier=sup,
        token="tok-stall-1",  # noqa: S106
        batch_id=batch_id,
        status=SupplierRefreshJob.Status.QUEUED,
    )

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    try:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.set_default_timeout(5_000)
        page.clock.install()

        # 1. Stalled fetch and stalled resp.json() must time out into the retry UI.
        page.add_init_script(f"""
            window.__pollMode = 'stall_fetch';
            window.__pollAttempts = 0;
            const origFetch = window.fetch.bind(window);
            window.fetch = (url, opts) => {{
                if (String(url).includes('/suppliers/status/')) {{
                    window.__pollAttempts += 1;
                    if (window.__pollMode === 'stall_fetch') {{
                        if (window.__pollAttempts >= 2) {{
                            return Promise.resolve({{
                                ok: true,
                                json: () => new Promise(() => {{}}),
                            }});
                        }}
                        return new Promise(() => {{}});
                    }}
                    if (window.__pollMode === 'done') {{
                        return Promise.resolve({{
                            ok: true,
                            json: () => Promise.resolve({{
                                active_count: 0,
                                queued_count: 0,
                                running_count: 0,
                                batch: {{
                                    id: '{batch_id}',
                                    total: 1,
                                    queued: 0,
                                    running: 0,
                                    succeeded: 1,
                                    failed: 0,
                                    done: 1,
                                }},
                                suppliers: [],
                            }}),
                        }});
                    }}
                }}
                return origFetch(url, opts);
            }};
            """)

        dir_url = reverse("admin:catalog_product_supplier")
        page.goto(f"{live_server.url}{dir_url}?batch={batch_id}", wait_until="load")
        retry_btn = page.locator("[data-supplier-poll-retry]")
        for _ in range(12):
            page.clock.run_for(12_000)
            if retry_btn.is_visible():
                break

        assert page.evaluate("window.__pollAttempts") >= 3
        banner = page.locator("[data-supplier-job-banner]")
        expect(banner).to_have_attribute("data-tone", "attention")
        expect(retry_btn).to_be_visible()

        SupplierRefreshJob.objects.filter(pk=job.pk).update(
            status=SupplierRefreshJob.Status.SUCCEEDED
        )
        page.evaluate("window.__pollMode = 'done'")
        with page.expect_navigation(wait_until="load"):
            retry_btn.click()
        assert f"batch={batch_id}" not in page.url

        # 2. Detail page banner must update from its own supplier status, never unrelated batch counters.
        detail_job = SupplierRefreshJob.objects.create(
            supplier=sup,
            token="tok-stall-2",  # noqa: S106
            batch_id="",
            status=SupplierRefreshJob.Status.QUEUED,
        )
        detail_page = context.new_page()
        detail_page.set_default_timeout(5_000)
        detail_page.clock.install()
        detail_page.add_init_script("""
            window.__detailState = 'running';
            const origFetch = window.fetch.bind(window);
            window.fetch = (url, opts) => {
                if (String(url).includes('/suppliers/status/')) {
                    const isDone = window.__detailState === 'done';
                    return Promise.resolve({
                        ok: true,
                        json: () => Promise.resolve({
                            active_count: isDone ? 1 : 2,
                            queued_count: 0,
                            running_count: isDone ? 1 : 2,
                            batch: {
                                id: 'unrelated-batch',
                                total: 9,
                                queued: 6,
                                running: 1,
                                succeeded: 2,
                                failed: 0,
                                done: 2,
                            },
                            suppliers: [
                                {
                                    key: 'stall_shop',
                                    job: {
                                        status: isDone ? 'succeeded' : 'running',
                                        label: isDone ? 'انجام شد' : 'در حال دریافت',
                                    },
                                }
                            ],
                        }),
                    });
                }
                return origFetch(url, opts);
            };
            """)
        detail_page.goto(f"{live_server.url}{_detail_url('stall_shop')}", wait_until="load")
        detail_banner = detail_page.locator("[data-supplier-job-banner]")
        expect(detail_banner).to_contain_text("در صف")
        detail_page.clock.run_for(3_000)
        expect(detail_banner).to_have_text("در حال دریافت")
        assert "۹" not in (detail_banner.text_content() or "")

        SupplierRefreshJob.objects.filter(pk=detail_job.pk).update(
            status=SupplierRefreshJob.Status.SUCCEEDED
        )
        detail_page.evaluate("window.__detailState = 'done'")
        with detail_page.expect_navigation(wait_until="load"):
            detail_page.clock.run_for(3_000)
    finally:
        context.close()


def test_copy_summary_matches_live_visible_estimate_across_unsaved_rate_edits(open_panel):
    from apps.catalog.models import SupplierItem, SupplierSettings

    now = timezone.now()
    SupplierSettings.objects.update_or_create(
        id=1, defaults={"usdt_rate_toman": Decimal("100000"), "mirrored_rate_synced": True}
    )
    snap = SupplierSnapshot.objects.create(
        key="copy-shop",
        display_name="Copy Shop",
        currency="MIXED",
        item_count=2,
        fetched_at=now,
        items_synced_at=now,
    )
    SupplierItem.objects.bulk_create(
        [
            SupplierItem(
                supplier=snap,
                product_id="usd-10",
                source_index=0,
                name="GPT Pro | Official 1M",
                search_text="gpt pro official 1m usd-10",
                product_type="account",
                price_amount=Decimal("10.00"),
                price_currency="USD",
                usd_equivalent_price=Decimal("10.00"),
                stock_status="in_stock",
                available=5,
                section_key="chatgpt",
            ),
            SupplierItem(
                supplier=snap,
                product_id="vnd-120k",
                source_index=1,
                name="Spotify Local VND",
                search_text="spotify local vnd vnd-120k",
                product_type="account",
                price_amount=Decimal("120000"),
                price_currency="VND",
                usd_equivalent_price=None,
                stock_status="in_stock",
                available=3,
                section_key="streaming_media",
            ),
        ]
    )

    for url in (
        reverse("admin:catalog_product_supplier_offers"),
        _detail_url("copy-shop"),
    ):
        page = open_panel(url)
        page.context.add_init_script("""
            window.__copied = [];
            Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: { writeText: async (text) => { window.__copied.push(text); } },
            });
            """)
        page.goto(page.url, wait_until="load")

        usd_card = page.locator("article.supplier-item", has_text="GPT Pro | Official 1M")
        usd_card.locator("details.supplier-details summary").click()
        copy_btn = usd_card.locator("[data-supplier-copy-summary]")
        expect(copy_btn).to_be_visible()

        # 1. Saved rate (100,000): visible and copied both show ۱,۰۰۰,۰۰۰ تومان.
        expect(usd_card.locator("[data-supplier-estimate]")).to_have_text("۱,۰۰۰,۰۰۰ تومان")
        copy_btn.click()
        copied = page.evaluate("window.__copied.at(-1)")
        assert "$10.00 (۱,۰۰۰,۰۰۰ تومان)" in copied
        assert "GPT Pro | Official 1M" in copied

        # 2. Unsaved rate edit (120,000): copied summary must match visible ۱,۲۰۰,۰۰۰ تومان.
        page.locator("#supplier-usdt-rate").fill("120,000")
        expect(usd_card.locator("[data-supplier-estimate]")).to_have_text("۱,۲۰۰,۰۰۰ تومان")
        copy_btn.click()
        copied_updated = page.evaluate("window.__copied.at(-1)")
        assert "$10.00 (۱,۲۰۰,۰۰۰ تومان)" in copied_updated
        assert "۱,۰۰۰,۰۰۰" not in copied_updated

        # 3. Unsaved cleared rate: copied summary uses native USD price without stale toman.
        page.locator("#supplier-usdt-rate").fill("")
        copy_btn.click()
        copied_cleared = page.evaluate("window.__copied.at(-1)")
        assert "$10.00" in copied_cleared
        assert "تومان" not in copied_cleared

        # 4. Unsaved invalid rate: copied summary uses native USD price without error text.
        page.locator("#supplier-usdt-rate").fill("not-a-rate")
        copy_btn.click()
        copied_invalid = page.evaluate("window.__copied.at(-1)")
        assert "$10.00" in copied_invalid
        assert "تومان" not in copied_invalid
        assert "معتبر نیست" not in copied_invalid

        # 5. Non-USD item copies native VND price cleanly.
        vnd_card = page.locator("article.supplier-item", has_text="Spotify Local VND")
        vnd_card.locator("details.supplier-details summary").click()
        vnd_card.locator("[data-supplier-copy-summary]").click()
        copied_vnd = page.evaluate("window.__copied.at(-1)")
        assert "120,000 VND" in copied_vnd
        assert "تومان" not in copied_vnd


@pytest.mark.parametrize("width", [1440, 390])
def test_directory_needs_review_and_single_supplier_retry_preserves_state(
    open_panel, settings, monkeypatch, width: int
) -> None:
    """Clicking Needs review opens attention; retrying one of two failed suppliers runs in place,
    leaves the other failed supplier untouched, and shows rate-limit and suspicious-drop actions."""
    from datetime import timedelta
    from decimal import Decimal
    from unittest.mock import MagicMock

    from django.utils import timezone

    from apps.catalog import supplier_queue
    from apps.catalog.models import SupplierItem, SupplierRefreshJob, SupplierSnapshot

    settings.SUPPLIER_CONNECTIONS = {
        key: {
            "profile_key": key,
            "adapter": "buyer_envelope_v2",
            "products_url": f"https://{key}.example/api/products",
            "balance_url": "",
            "api_key": f"secret-{key}",
            "auth_header": "X-Api-Key",
            "auth_scheme": "header",
            "catalog_mode": "full",
        }
        for key in ("sup_a", "sup_b", "sup_rl", "sup_drop", "sup_ok")
    }

    now = timezone.now()
    old_fetch = now - timedelta(hours=2)
    old_attempt = now - timedelta(minutes=8)

    snap_a = SupplierSnapshot.objects.create(
        key="sup_a",
        display_name="Retry Alpha",
        item_count=1,
        fetched_at=old_fetch,
        last_attempted_at=old_attempt,
        last_error_code="timeout",
        last_error_at=old_attempt,
    )
    snap_b = SupplierSnapshot.objects.create(
        key="sup_b",
        display_name="Untouched Beta",
        item_count=1,
        fetched_at=old_fetch,
        last_attempted_at=old_attempt,
        last_error_code="upstream_error",
        last_error_at=old_attempt,
    )
    snap_rl = SupplierSnapshot.objects.create(
        key="sup_rl",
        display_name="Limited Gamma",
        item_count=1,
        fetched_at=old_fetch,
        last_attempted_at=old_attempt,
        last_error_code="rate_limited",
        last_error_at=old_attempt,
        retry_after_until=now + timedelta(minutes=4),
    )
    snap_drop = SupplierSnapshot.objects.create(
        key="sup_drop",
        display_name="Drop Delta",
        item_count=2,
        fetched_at=old_fetch,
        last_attempted_at=old_attempt,
        last_error_code="suspicious_drop",
        last_error_at=old_attempt,
    )
    SupplierSnapshot.objects.create(
        key="sup_ok",
        display_name="Healthy Epsilon",
        item_count=1,
        fetched_at=now - timedelta(minutes=5),
        last_attempted_at=now - timedelta(minutes=5),
    )
    for snap in (snap_a, snap_b, snap_rl, snap_drop):
        SupplierItem.objects.create(
            supplier=snap,
            product_id=f"{snap.key}-1",
            name=f"{snap.display_name} Offer",
            price_amount=Decimal("6.00"),
            usd_equivalent_price=Decimal("6.00"),
            stock_status="in_stock",
            available=5,
        )

    enqueue_mock = MagicMock()
    monkeypatch.setattr(supplier_queue, "execute_supplier_refresh_job", enqueue_mock)

    page = open_panel(reverse("admin:catalog_product_supplier"), width=width)
    page.evaluate("window.__dirStayed = true")
    # 1. Click Needs review tile to open attention filter.
    page.locator("[data-attention-tile]").click()
    expect(page.locator('[data-dir-status="attention"]')).to_have_attribute("aria-current", "true")
    expect(page.locator('[data-dir-item][data-supplier-key="sup_ok"]')).to_be_hidden()
    expect(page.locator('[data-dir-item][data-supplier-key="sup_a"]')).to_be_visible()
    expect(page.locator('[data-dir-item][data-supplier-key="sup_b"]')).to_be_visible()

    # 2. Verify rate-limit disabled button and suspicious-drop review link.
    rl_card = page.locator('[data-dir-item][data-supplier-key="sup_rl"]')
    expect(rl_card.locator("[data-supplier-retry-btn]")).to_be_disabled()
    expect(rl_card.locator("[data-supplier-next-hint]")).to_contain_text("محدودیت نرخ")

    drop_card = page.locator('[data-dir-item][data-supplier-key="sup_drop"]')
    drop_link = drop_card.locator("[data-supplier-drop-link]")
    expect(drop_link).to_be_visible()
    assert (drop_link.get_attribute("href") or "").endswith("#supplier-drop-review")
    expect(drop_card.locator("[data-supplier-retry-form]")).to_be_hidden()

    # 3. Switch to Table view and verify table recovery details + retry only sup_a.
    page.locator('[data-dir-view="table"]').click()
    expect(page.locator("[data-dir-table-wrap]")).to_be_visible()
    row_a = page.locator('[data-dir-row][data-supplier-key="sup_a"]')
    row_b = page.locator('[data-dir-row][data-supplier-key="sup_b"]')
    expect(row_a.locator("[data-supplier-retry-btn]")).to_have_text("تلاش مجدد")
    expect(row_b.locator("[data-supplier-error-text]")).to_be_visible()

    row_a.locator("[data-supplier-retry-btn]").click()
    expect(row_a.locator("[data-supplier-job-pill]")).to_be_visible()
    expect(row_a.locator("[data-supplier-job-pill]")).to_contain_text("در صف")
    assert page.evaluate("window.__dirStayed === true"), "retrying reloaded the directory"
    expect(page.locator("[data-dir-table-wrap]")).to_be_visible()
    expect(page.locator('[data-dir-status="attention"]')).to_have_attribute("aria-current", "true")

    assert SupplierRefreshJob.objects.filter(supplier=snap_a).count() == 1
    assert SupplierRefreshJob.objects.filter(supplier=snap_b).count() == 0

    # Simulate worker completing sup_a cleanly and verify in-place final status update.
    job_a = SupplierRefreshJob.objects.get(supplier=snap_a)
    job_a.status = SupplierRefreshJob.Status.SUCCEEDED
    job_a.finished_at = timezone.now()
    job_a.save(update_fields=["status", "finished_at"])
    snap_a.last_error_code = ""
    snap_a.last_error_at = None
    snap_a.fetched_at = timezone.now()
    snap_a.refresh_token = ""
    snap_a.refresh_expires_at = None
    snap_a.save(
        update_fields=[
            "last_error_code",
            "last_error_at",
            "fetched_at",
            "refresh_token",
            "refresh_expires_at",
        ]
    )

    expect(row_a.locator("[data-supplier-feedback]")).to_contain_text("بروزرسانی انجام شد")
    # sup_b stays untouched in failure state with its original error visible.
    expect(row_b.locator("[data-supplier-error-text]")).to_be_visible()
    expect(row_b.locator("[data-supplier-job-pill]")).to_be_hidden()
    assert page.evaluate("window.__dirStayed === true")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")


def test_single_retry_tracks_exact_job_ignores_late_status_and_survives_bulk_finish(
    browser, live_server, settings, monkeypatch
):
    """A late status response for an older job must not stop tracking a new retry, and a bulk
    batch finishing must not reload the page out from under an active individual retry."""
    import json
    from datetime import timedelta
    from unittest.mock import MagicMock

    from django.test import Client

    from apps.accounts.models import User
    from apps.catalog import supplier_queue
    from apps.catalog.models import SupplierRefreshJob
    from apps.core.tests.test_panel_session import browser_cookies

    settings.SUPPLIER_CONNECTIONS = {
        "bulk_shop": {
            "profile_key": "bulk_shop",
            "adapter": "flat_catalog_v1",
            "products_url": "https://example.invalid/bulk",
            "balance_url": "",
            "api_key": "k-bulk",
            "api_secret": "",
            "auth_header": "Authorization",
            "auth_scheme": "Bearer",
            "catalog_mode": "full",
            "default_currency": "USD",
            "query_string": "",
            "slot_id": "1",
        },
        "solo_shop": {
            "profile_key": "solo_shop",
            "adapter": "flat_catalog_v1",
            "products_url": "https://example.invalid/solo",
            "balance_url": "",
            "api_key": "k-solo",
            "api_secret": "",
            "auth_header": "Authorization",
            "auth_scheme": "Bearer",
            "catalog_mode": "full",
            "default_currency": "USD",
            "query_string": "",
            "slot_id": "2",
        },
    }
    now = timezone.now()
    old_fetch = now - timedelta(hours=3)
    batch_id = "d" * 32

    snap_bulk = SupplierSnapshot.objects.create(
        key="bulk_shop",
        display_name="Bulk Shop",
        item_count=1,
        fetched_at=old_fetch,
        last_attempted_at=now - timedelta(minutes=2),
    )
    snap_solo = SupplierSnapshot.objects.create(
        key="solo_shop",
        display_name="Solo Retry Shop",
        item_count=1,
        fetched_at=old_fetch,
        last_attempted_at=now - timedelta(minutes=5),
        last_error_code="timeout",
        last_error_at=now - timedelta(minutes=5),
    )
    bulk_job = SupplierRefreshJob.objects.create(
        supplier=snap_bulk,
        token="tok-bulk-1",  # noqa: S106
        batch_id=batch_id,
        status=SupplierRefreshJob.Status.RUNNING,
    )
    old_solo_job = SupplierRefreshJob.objects.create(
        supplier=snap_solo,
        token="tok-solo-old",  # noqa: S106
        status=SupplierRefreshJob.Status.FAILED,
        error_code="timeout",
        queued_at=now - timedelta(minutes=5),
        finished_at=now - timedelta(minutes=4),
    )

    monkeypatch.setattr(supplier_queue, "execute_supplier_refresh_job", MagicMock())
    operator = User.objects.create_superuser("exact-job@example.test")
    client = Client()
    client.force_login(operator)

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    try:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.set_default_timeout(8_000)

        status_path = reverse("admin:catalog_product_supplier_status")
        status_phase = {"step": "stale_then_bulk_done"}

        def handle_status(route):
            resp = route.fetch()
            data = json.loads(resp.text())
            if status_phase["step"] == "stale_then_bulk_done":
                # Simulate an older status response that reports old_solo_job (FAILED) while
                # also reporting the bulk batch as completed.
                data["batch"] = {
                    "id": batch_id,
                    "total": 1,
                    "queued": 0,
                    "running": 0,
                    "succeeded": 1,
                    "failed": 0,
                    "done": 1,
                }
                for row in data["suppliers"]:
                    if row["key"] == "solo_shop":
                        row["job"] = {
                            "id": old_solo_job.pk,
                            "status": "failed",
                            "label": "ناموفق",
                            "error_code": "timeout",
                            "error_message": "پاسخ از تأمین‌کننده دریافت نشد.",
                        }
                status_phase["step"] = "live"
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(data),
            )

        page.route(f"**{status_path}*", handle_status)

        dir_url = reverse("admin:catalog_product_supplier")
        page.goto(f"{live_server.url}{dir_url}?batch={batch_id}", wait_until="load")
        page.evaluate("window.__noReload = true")

        # Start individual retry on solo_shop while the bulk batch is running.
        solo_card = page.locator('[data-dir-item][data-supplier-key="solo_shop"]')
        solo_card.locator("[data-supplier-retry-btn]").click()
        expect(solo_card.locator("[data-supplier-job-pill]")).to_be_visible()

        new_solo_job = SupplierRefreshJob.objects.filter(supplier=snap_solo).order_by("-id").first()
        assert new_solo_job is not None and new_solo_job.pk > old_solo_job.pk

        # Wait until the stale + bulk-finished status poll has been processed.
        page.wait_for_function(
            "() => !window.location.search.includes('batch=')",
            timeout=6_000,
        )
        # Page must NOT have reloaded, and solo_shop must still be actively tracked (not falsely failed).
        assert page.evaluate("window.__noReload === true")
        expect(solo_card.locator("[data-supplier-job-pill]")).to_be_visible()
        expect(solo_card.locator("[data-supplier-feedback]")).to_be_hidden()

        # Now finish bulk_job and new_solo_job in DB; next poll must report solo_shop succeeded.
        SupplierRefreshJob.objects.filter(pk=bulk_job.pk).update(
            status=SupplierRefreshJob.Status.SUCCEEDED, finished_at=timezone.now()
        )
        SupplierRefreshJob.objects.filter(pk=new_solo_job.pk).update(
            status=SupplierRefreshJob.Status.SUCCEEDED, finished_at=timezone.now()
        )
        snap_solo.last_error_code = ""
        snap_solo.last_error_at = None
        snap_solo.fetched_at = timezone.now()
        snap_solo.refresh_token = ""
        snap_solo.refresh_expires_at = None
        snap_solo.save(
            update_fields=[
                "last_error_code",
                "last_error_at",
                "fetched_at",
                "refresh_token",
                "refresh_expires_at",
            ]
        )

        expect(solo_card.locator("[data-supplier-feedback]")).to_contain_text("بروزرسانی انجام شد")
        assert page.evaluate("window.__noReload === true")
    finally:
        context.close()


def test_simultaneous_bulk_and_single_retry_completion_preserves_feedback_without_reload(
    browser, live_server, settings, monkeypatch
):
    """When a bulk refresh and an individual retry finish in the exact same status response,
    the directory must strip ?batch= in place without reloading and keep the single retry's
    final feedback visible."""
    from datetime import timedelta
    from unittest.mock import MagicMock

    from django.test import Client

    from apps.accounts.models import User
    from apps.catalog import supplier_queue
    from apps.catalog.models import SupplierRefreshJob
    from apps.core.tests.test_panel_session import browser_cookies

    settings.SUPPLIER_CONNECTIONS = {
        "bulk_same": {
            "profile_key": "bulk_same",
            "adapter": "flat_catalog_v1",
            "products_url": "https://example.invalid/bulk-same",
            "balance_url": "",
            "api_key": "k-bulk-same",
            "api_secret": "",
            "auth_header": "Authorization",
            "auth_scheme": "Bearer",
            "catalog_mode": "full",
            "default_currency": "USD",
            "query_string": "",
            "slot_id": "1",
        },
        "solo_same": {
            "profile_key": "solo_same",
            "adapter": "flat_catalog_v1",
            "products_url": "https://example.invalid/solo-same",
            "balance_url": "",
            "api_key": "k-solo-same",
            "api_secret": "",
            "auth_header": "Authorization",
            "auth_scheme": "Bearer",
            "catalog_mode": "full",
            "default_currency": "USD",
            "query_string": "",
            "slot_id": "2",
        },
    }
    now = timezone.now()
    old_fetch = now - timedelta(hours=3)
    batch_id = "e" * 32

    snap_bulk = SupplierSnapshot.objects.create(
        key="bulk_same",
        display_name="Bulk Same Shop",
        item_count=1,
        fetched_at=old_fetch,
        last_attempted_at=now - timedelta(minutes=2),
    )
    snap_solo = SupplierSnapshot.objects.create(
        key="solo_same",
        display_name="Solo Same Shop",
        item_count=1,
        fetched_at=old_fetch,
        last_attempted_at=now - timedelta(minutes=5),
        last_error_code="timeout",
        last_error_at=now - timedelta(minutes=5),
    )
    bulk_job = SupplierRefreshJob.objects.create(
        supplier=snap_bulk,
        token="tok-bulk-same-1",  # noqa: S106
        batch_id=batch_id,
        status=SupplierRefreshJob.Status.RUNNING,
    )

    monkeypatch.setattr(supplier_queue, "execute_supplier_refresh_job", MagicMock())
    operator = User.objects.create_superuser("same-poll@example.test")
    client = Client()
    client.force_login(operator)

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    try:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.set_default_timeout(8_000)

        dir_url = reverse("admin:catalog_product_supplier")
        page.goto(f"{live_server.url}{dir_url}?batch={batch_id}", wait_until="load")
        page.evaluate("window.__noReloadSamePoll = true")

        # Start individual retry on solo_same while the bulk batch is running.
        solo_card = page.locator('[data-dir-item][data-supplier-key="solo_same"]')
        solo_card.locator("[data-supplier-retry-btn]").click()
        expect(solo_card.locator("[data-supplier-job-pill]")).to_be_visible()

        solo_job = SupplierRefreshJob.objects.get(supplier=snap_solo)

        # Complete BOTH the bulk batch job and the individual retry before the next status poll.
        finished = timezone.now()
        SupplierRefreshJob.objects.filter(pk=bulk_job.pk).update(
            status=SupplierRefreshJob.Status.SUCCEEDED, finished_at=finished
        )
        SupplierRefreshJob.objects.filter(pk=solo_job.pk).update(
            status=SupplierRefreshJob.Status.SUCCEEDED, finished_at=finished
        )
        snap_solo.last_error_code = ""
        snap_solo.last_error_at = None
        snap_solo.fetched_at = finished
        snap_solo.refresh_token = ""
        snap_solo.refresh_expires_at = None
        snap_solo.save(
            update_fields=[
                "last_error_code",
                "last_error_at",
                "fetched_at",
                "refresh_token",
                "refresh_expires_at",
            ]
        )

        # Next status response finishes both together: ?batch= is stripped in place with no reload
        # and the single retry's completion feedback remains visible.
        expect(solo_card.locator("[data-supplier-feedback]")).to_contain_text("بروزرسانی انجام شد")
        page.wait_for_function(
            "() => !window.location.search.includes('batch=')",
            timeout=6_000,
        )
        assert page.evaluate("window.__noReloadSamePoll === true")
        expect(page.locator("[data-supplier-job-banner]")).to_be_hidden()
        expect(solo_card.locator("[data-supplier-feedback]")).to_contain_text("بروزرسانی انجام شد")
    finally:
        context.close()


def test_idle_page_poll_recovery_refreshes_wallet_diffs_and_clears_rate_limit(
    browser, live_server, settings, monkeypatch
):
    """From an idle directory, three failed status polls expose a recheck action that resumes
    checking the accepted job without creating another one, updates wallet/diff details on
    completion, and clears stale rate-limit copy when retry unlocks."""
    from datetime import timedelta
    from decimal import Decimal
    from unittest.mock import MagicMock

    from django.test import Client

    from apps.accounts.models import User
    from apps.catalog import supplier_queue
    from apps.catalog.models import SupplierRefreshJob
    from apps.core.tests.test_panel_session import browser_cookies

    settings.SUPPLIER_CONNECTIONS = {
        "wallet_shop": {
            "profile_key": "wallet_shop",
            "adapter": "flat_catalog_v1",
            "products_url": "https://example.invalid/wallet",
            "balance_url": "https://example.invalid/wallet/balance",
            "api_key": "k-wallet",
            "api_secret": "",
            "auth_header": "Authorization",
            "auth_scheme": "Bearer",
            "catalog_mode": "full",
            "default_currency": "USD",
            "query_string": "",
            "slot_id": "1",
        },
        "rl_shop": {
            "profile_key": "rl_shop",
            "adapter": "flat_catalog_v1",
            "products_url": "https://example.invalid/rl",
            "balance_url": "",
            "api_key": "k-rl",
            "api_secret": "",
            "auth_header": "Authorization",
            "auth_scheme": "Bearer",
            "catalog_mode": "full",
            "default_currency": "USD",
            "query_string": "",
            "slot_id": "2",
        },
    }
    now = timezone.now()
    snap_w = SupplierSnapshot.objects.create(
        key="wallet_shop",
        display_name="Wallet Recovery Shop",
        item_count=1,
        fetched_at=now - timedelta(hours=4),
        last_attempted_at=now - timedelta(minutes=5),
        last_error_code="timeout",
        last_error_at=now - timedelta(minutes=5),
        wallet_balance_amount=Decimal("10.00"),
        wallet_balance_currency="USD",
        wallet_balance_updated_at=now - timedelta(hours=4),
        wallet_error_code="wallet_timeout",
    )
    SupplierSnapshot.objects.create(
        key="rl_shop",
        display_name="Short Limit Shop",
        item_count=1,
        fetched_at=now - timedelta(hours=4),
        last_attempted_at=now - timedelta(minutes=2),
        last_error_code="rate_limited",
        last_error_at=now - timedelta(minutes=2),
        retry_after_until=now + timedelta(seconds=2),
    )
    monkeypatch.setattr(supplier_queue, "execute_supplier_refresh_job", MagicMock())

    operator = User.objects.create_superuser("idle-recover@example.test")
    client = Client()
    client.force_login(operator)

    context = browser.new_context(viewport={"width": 1440, "height": 900})
    try:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.set_default_timeout(8_000)

        status_path = reverse("admin:catalog_product_supplier_status")
        fail_status = {"enabled": True, "calls": 0}

        def handle_status(route):
            fail_status["calls"] += 1
            if fail_status["enabled"]:
                route.fulfill(status=503, body="unavailable")
                return
            route.continue_()

        page.route(f"**{status_path}*", handle_status)
        page.clock.install()

        page.goto(live_server.url + reverse("admin:catalog_product_supplier"), wait_until="load")
        # 1. Rate-limited supplier unlocks after 2s and clears the stale rate-limit message.
        rl_card = page.locator('[data-dir-item][data-supplier-key="rl_shop"]')
        expect(rl_card.locator("[data-supplier-retry-btn]")).to_be_disabled()
        expect(rl_card.locator("[data-supplier-next-hint]")).to_contain_text("محدودیت نرخ")
        page.clock.run_for(3_000)
        expect(rl_card.locator("[data-supplier-retry-btn]")).to_be_enabled()
        expect(rl_card.locator("[data-supplier-next-hint]")).not_to_contain_text("محدودیت نرخ")
        expect(rl_card.locator("[data-supplier-error-text]")).to_be_hidden()

        # 2. Idle page starts retry on wallet_shop, then 3 status polls fail -> recovery control appears.
        w_card = page.locator('[data-dir-item][data-supplier-key="wallet_shop"]')
        expect(w_card.locator("[data-supplier-wallet-cell]")).to_contain_text("$10.00")
        expect(w_card.locator("[data-supplier-wallet-cell]")).to_contain_text("آخرین بررسی ناموفق")
        expect(page.locator("[data-overview-wallet-total]")).to_have_text("$10.00")

        w_card.locator("[data-supplier-retry-btn]").click()
        expect(w_card.locator("[data-supplier-job-pill]")).to_be_visible()
        assert SupplierRefreshJob.objects.filter(supplier=snap_w).count() == 1

        row_recheck = w_card.locator("[data-supplier-row-poll-retry]")
        for _ in range(8):
            page.clock.run_for(11_000)
            if row_recheck.is_visible():
                break
        expect(row_recheck).to_be_visible()
        expect(page.locator("[data-supplier-poll-retry]")).to_be_visible()

        # Complete the existing job with updated wallet balance, cleared wallet error, and diff chips.
        job_w = SupplierRefreshJob.objects.get(supplier=snap_w)
        job_w.status = SupplierRefreshJob.Status.SUCCEEDED
        job_w.finished_at = timezone.now()
        job_w.save(update_fields=["status", "finished_at"])
        snap_w.last_error_code = ""
        snap_w.last_error_at = None
        snap_w.fetched_at = timezone.now()
        snap_w.wallet_balance_amount = Decimal("88.25")
        snap_w.wallet_balance_currency = "USD"
        snap_w.wallet_balance_updated_at = timezone.now()
        snap_w.wallet_error_code = ""
        snap_w.last_diff_summary = {"price_drops": 3, "restocked": 1}
        snap_w.refresh_token = ""
        snap_w.refresh_expires_at = None
        snap_w.save()

        fail_status["enabled"] = False
        row_recheck.click()
        expect(w_card.locator("[data-supplier-feedback]")).to_contain_text("بروزرسانی انجام شد")
        # Must NOT have created a second refresh job.
        assert SupplierRefreshJob.objects.filter(supplier=snap_w).count() == 1
        # Wallet balance, cleared wallet error, wallet total KPI, and diff chips are all refreshed.
        expect(w_card.locator("[data-supplier-wallet-cell]")).to_contain_text("$88.25")
        expect(w_card.locator("[data-supplier-wallet-cell]")).not_to_contain_text(
            "آخرین بررسی ناموفق"
        )
        expect(page.locator("[data-overview-wallet-total]")).to_have_text("$88.25")
        expect(w_card.locator("[data-supplier-diff-chips]")).to_be_visible()
        expect(w_card.locator("[data-supplier-diff-chips]")).to_contain_text("کاهش قیمت")
    finally:
        context.close()
