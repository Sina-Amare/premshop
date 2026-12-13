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
    page.locator('[data-section-pill="claude"]').click()
    expect(page.locator("article.supplier-item:visible")).to_have_count(1)
    expect(page.locator("article.supplier-item:visible")).to_contain_text("Claude API")
    assert page.evaluate("window.__noReloadToken") == 42
    assert "section=claude" in page.url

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
