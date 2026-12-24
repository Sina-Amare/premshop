"""Browser verification for Watch Overview and Plan Review at 390px and 1440px."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from apps.catalog import supplier_feed, supplier_watch
from apps.catalog.models import Category, Plan, Product, SupplierAlert
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_supplier_watch import _make_supplier_and_item

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


def _seed_watch_plan() -> Plan:
    supplier_feed.save_shared_usdt_rate(290_000)
    long_url = "https://supplier.example/" + "segment/" * 18 + "unbroken-warranty-token"
    cat, _ = Category.objects.get_or_create(slug="ai-watch-b", defaults={"name": "هوش مصنوعی"})
    prod = Product.objects.create(
        category=cat,
        name="ChatGPT Plus",
        slug="chatgpt-plus-watch-b",
        short_description="دسترسی کامل به مدل‌ها.",
        usage_notes="- اکانت آماده.",
        refund_note="بازگشت روزهای باقی‌مانده در صورت قطع سرویس.",
        delivery_type=Product.DeliveryType.READY_ACCOUNT,
        warranty=Product.Warranty.DAYS_28,
        status=Product.Status.ACTIVE,
    )
    plan = Plan.objects.create(
        product=prod,
        title="۱ ماهه",
        duration_days=30,
        cost_price=Decimal(1_900_000),
        sale_price=Decimal(3_800_000),
        input_type=Plan.InputType.NONE,
        telegram_required=False,
    )
    sup, item = _make_supplier_and_item(
        key="primary",
        product_id="6b2823f94abacf639ff03e22",
        name="<script>window.__xss=1</script> ChatGPT Plus UPI 1 Month (28D warranty)",
        description=(
            '<img src=x onerror="window.__xss=2"> Use Codex freely. '
            f"Warranty only if account DIE or PACKAGE FALLS. {long_url}"
        ),
        price="6.8200",
        usd_price="6.8200",
        available=4,
        purchase_requirements={"customer_email": True},
    )
    sup.display_name = "<script>window.__xss=3</script> UPI Primary"
    sup.save(update_fields=["display_name"])
    link = supplier_watch.add_plan_link(plan.pk, item.pk)
    SupplierAlert.objects.create(
        dedupe_key="browser-failed-alert",
        kind=SupplierAlert.Kind.PRICE_HIKE,
        severity=SupplierAlert.Severity.URGENT,
        silent=False,
        plan=plan,
        link=link,
        supplier=sup,
        title="افزایش قیمت تأمین‌کننده: ChatGPT Plus · ۱ ماهه",
        body_html="<b>تست هشدار ناموفق</b>",
        status=SupplierAlert.Status.FAILED,
        last_error="http_502",
        created_at=timezone.now(),
    )
    return plan


@pytest.mark.parametrize("width", [390, 1440])
def test_watch_empty_error_long_content_and_price_flow(
    open_panel: Callable[..., Page], width: int
) -> None:
    directory_url = reverse("admin:catalog_product_supplier")
    watch_url = reverse("admin:catalog_product_supplier_watch")

    # 1. Open supplier directory and navigate via the sidebar into the empty state.
    page = open_panel(directory_url, width=width, height=900)
    if width < 1280:
        page.get_by_role("button", name="منو", exact=True).click()
    page.locator(f'#nav-sidebar a[href="{watch_url}"]').click()
    page.wait_for_url(f"**{watch_url}")
    expect(page.locator("#watch-plans-heading")).to_be_attached()
    expect(page.locator(".supply-empty")).to_be_visible()
    assert (
        page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        <= 0
    )

    # 2. Seed a link that waits for a word, with long unbroken URL, hostile markup, and a failed alert.
    plan = _seed_watch_plan()
    plan_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk})
    page.goto(page.url)
    page.wait_for_load_state("load")

    assert page.evaluate("window.__xss") is None
    assert (
        page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        <= 0
    )

    # Navigate to Plan Review from Watch Overview table/list link.
    page.locator(f'a[href^="{plan_url}"]').first.click()
    page.wait_for_load_state("load")
    expect(page.locator("#watch-plan-title")).to_be_visible()
    assert page.evaluate("window.__xss") is None
    assert (
        page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        <= 0
    )

    # The offer differs from the plan, so it waits for one word; the price can be set meanwhile.
    expect(page.locator("#approve-sale")).to_be_visible()
    with page.expect_navigation():
        page.get_by_role("button", name="تأیید با همین تفاوت", exact=True).click(no_wait_after=True)
    page.wait_for_load_state("load")
    plan.refresh_from_db()
    assert (plan.cost_price, plan.supplier_stock) == (Decimal(1_977_800), 4)
    expect(page.locator(".plan-supplier").get_by_text("تأمین‌کننده‌ی فعلی")).to_be_visible()
    assert page.evaluate("window.__xss") is None

    # A price under the cost comes back with what is lost, and is saved once that is ticked.
    page.fill("#approve-sale", "1900000")
    with page.expect_navigation():
        page.locator(".watch-approval-form button[type='submit']").click(no_wait_after=True)
    page.wait_for_load_state("load")
    expect(page.locator("#approval-error")).to_be_focused()
    loss = page.get_by_role("checkbox", name="هر فروش ۷۷,۸۰۰ تومان ضرر دارد")
    expect(loss).not_to_be_checked()
    assert (
        page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        <= 0
    )
    page.fill("#approve-sale", "3850000")
    with page.expect_navigation():
        page.locator(".watch-approval-form button[type='submit']").click(no_wait_after=True)
    page.wait_for_load_state("load")
    expect(page.get_by_text("هر فروش ۱,۸۷۲,۲۰۰ تومان سود دارد")).to_be_visible()

    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (Decimal(1_977_800), Decimal(3_850_000))

    # The product's page says how the plan is supplied, and the supplier's text stays text.
    product_url = reverse("admin:catalog_product_change", args=[plan.product_id])
    with page.expect_navigation():
        page.locator(f'a[href^="{product_url}"]').first.click(no_wait_after=True)
    page.wait_for_load_state("load")
    expect(page.locator(".form-guide__plan").first).to_be_visible()
    expect(page.locator(".plan-supply__links").first).to_be_visible()
    assert page.evaluate("window.__xss") is None
    assert (
        page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        <= 0
    )
