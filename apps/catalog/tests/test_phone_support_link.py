"""Support one tap away from the top of the page or the footer, on every phone page.

From 1150px down the header's own support block has no room, so the same link
ends the categories row; on a phone the FAQ link gives up its place there and
becomes the last row of the opened categories list.
"""

import re
from itertools import pairwise
from pathlib import Path

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from apps.catalog.models import Category, Plan, Product
from apps.core import support

pytestmark = pytest.mark.django_db

PHONE = {"width": 390, "height": 844}
SHELVES = [
    ("هوش مصنوعی", "ai", "ChatGPT Plus"),
    ("ابزار توسعه", "dev", "GitHub Copilot"),
    ("سرگرمی", "media", "Spotify Premium"),
    ("گیفت کارت", "gift", "Apple Gift Card"),
]
PAGES = ["/", "/c/ai/", "/search/?q=spotify", "/cart/", "/p/spotify/"]
AWAY = re.compile(r"\bv-header--away\b")
COMPACT = re.compile(r"\bv-header--compact\b")


@pytest.fixture
def shop():
    """The four shelves the shop opens with, so the categories row is as full as the real one."""
    for order, (name, slug, product) in enumerate(SHELVES):
        category = Category.objects.create(name=name, slug=slug, sort_order=order)
        made = Product.objects.create(
            category=category,
            name=product,
            slug="spotify" if slug == "media" else f"{slug}-product",
            status=Product.Status.ACTIVE,
        )
        Plan.objects.create(product=made, title="یک ماهه", cost_price=1, sale_price=200000)


def name() -> str:
    return f"پشتیبانی {support.details()['hours']} در تلگرام"


def row_support(page):
    return page.locator(".v-navline").get_by_role("link", name=name(), exact=True)


def header_height(page) -> float:
    return page.locator(".v-header").bounding_box()["height"]


def shoot(page, url: str, path: Path) -> None:
    """A screenshot proves only the page it shows, so its address and header are checked first."""
    assert page.url == url
    expect(page.get_by_role("banner")).to_be_visible()
    page.screenshot(path=str(path))


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", PAGES)
def test_support_is_one_tap_away_on_every_phone_page(browser, live_server, shop, path, tmp_path):
    details = support.details()
    page = browser.new_page(viewport=PHONE)
    url = live_server.url + path
    link = row_support(page)
    try:
        page.goto(url)
        expect(link).to_be_in_viewport(ratio=1)
        assert link.get_attribute("href") == details["telegram_url"]
        expect(link.locator("small")).to_have_text(details["hours"])
        box = link.bounding_box()
        assert box["width"] >= 44 and box["height"] >= 44, box
        # The 44px target fits the row, and the stylesheet's header offset matches the header
        # before rails.js measures it, so nothing jumps when the script takes over.
        declared = page.evaluate(
            "() => { const root = document.documentElement; root.style.removeProperty('--hdr-h');"
            " return parseFloat(getComputedStyle(root).getPropertyValue('--hdr-h')); }"
        )
        assert abs(header_height(page) - declared) < 1, (header_height(page), declared)
        shoot(page, url, tmp_path / f"{path.strip('/').split('/')[0] or 'home'}-390.png")

        # The header steps aside reading down and returns as one short row on the way up;
        # the link is back with the full header at the top of the page.
        page.evaluate("document.body.style.minHeight = '4000px'")
        page.mouse.wheel(0, 1000)
        expect(page.locator(".v-header")).to_have_class(AWAY)
        expect(link).not_to_be_in_viewport()
        # The header takes its short shape only once it is out of sight; reading back up
        # before then brings the full header back, which is not what this checks.
        expect(page.locator(".v-header")).to_have_class(COMPACT)
        page.mouse.wheel(0, -200)
        expect(page.locator(".v-header")).not_to_have_class(AWAY)
        expect(link).not_to_be_in_viewport()
        page.evaluate("scrollTo({top: 0, behavior: 'instant'})")
        expect(link).to_be_in_viewport(ratio=1)
        # The returning short row has no support link, so the footer must carry one.
        page.evaluate("document.body.style.minHeight = ''")
        page.evaluate("scrollTo({top: document.documentElement.scrollHeight, behavior: 'instant'})")
        footer_links = page.locator(f".v-footer a[href='{details['telegram_url']}']")
        assert footer_links.count() > 0
        shown = footer_links.evaluate_all(
            "links => links.some(a => { const r = a.getBoundingClientRect();"
            " return r.width > 0 && r.height > 0 && r.top >= 0 && r.bottom <= innerHeight; })"
        )
        assert shown, "no footer support link is visible at the bottom of the page"
    finally:
        page.close()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_on_a_phone_the_faq_moves_into_the_categories_list(browser, live_server, shop, tmp_path):
    page = browser.new_page(viewport=PHONE)
    url = live_server.url + reverse("category", args=["ai"])
    try:
        page.goto(url)
        expect(page.locator(".v-navline a[href='/faq/']:visible")).to_have_count(0)
        page.locator(".v-mobile-cats summary").click()
        menu = page.get_by_role("navigation", name="دسته‌بندی سرویس‌ها در موبایل")
        last = menu.get_by_role("link").last
        expect(last).to_have_text("سؤال‌های پرتکرار")
        expect(last).to_be_in_viewport(ratio=1)
        assert last.get_attribute("href") == reverse("faq")
        assert last.bounding_box()["height"] >= 44
        shoot(page, url, tmp_path / "categories-open-390.png")
    finally:
        page.close()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [320, 360])
def test_on_a_small_phone_nothing_in_the_row_wraps_or_overflows(browser, live_server, shop, width):
    page = browser.new_page(viewport={"width": width, "height": 740})
    try:
        page.goto(live_server.url + "/")
        expect(row_support(page)).to_be_visible()
        found = page.evaluate("""() => {
            const row = document.querySelector('.v-navline__inner'), edge = row.getBoundingClientRect();
            const wrapped = [], outside = [];
            const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
            for (let node; (node = walker.nextNode());) {
              // Only what shows: a closed menu lays its text out in no width at all.
              if (!node.textContent.trim() || !node.parentElement.checkVisibility()) continue;
              const range = document.createRange();
              range.selectNodeContents(node);
              if (new Set([...range.getClientRects()].map(r => Math.round(r.top))).size > 1)
                wrapped.push(node.textContent.trim());
            }
            for (const item of row.children) {
              const box = item.getBoundingClientRect();
              if (box.width && (box.left < edge.left - 0.5 || box.right > edge.right + 0.5))
                outside.push(item.className);
            }
            return {wrapped, outside, wide: document.documentElement.scrollWidth > innerWidth};
        }""")
        assert found == {"wrapped": [], "outside": [], "wide": False}, found
        # The search button's 44px target sets the row's height.
        assert 131 <= header_height(page) < 132, header_height(page)
    finally:
        page.close()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [761, 900, 1001, 1150])
def test_from_761_to_1150_the_row_holds_categories_faq_and_support(
    browser, live_server, shop, width, tmp_path
):
    page = browser.new_page(viewport={"width": width, "height": 900})
    url = live_server.url + "/"
    row = page.locator(".v-navline__inner")
    items = [
        row.locator(".v-desktop-cats" if width > 1000 else ".v-mobile-cats summary"),
        row.locator(".v-help"),
        row_support(page),
    ]
    try:
        page.goto(url)
        for item in items:
            expect(item).to_be_visible()
        expect(page.locator(".v-header__main .v-support")).to_be_hidden()
        # One line: every item's middle inside the row, side by side in reading order,
        # and the header as tall as it was before the link joined the row.
        edge = row.bounding_box()
        boxes = [item.bounding_box() for item in items]
        for box in boxes:
            assert edge["y"] <= box["y"] + box["height"] / 2 <= edge["y"] + edge["height"], box
        assert all(a["x"] >= b["x"] + b["width"] for a, b in pairwise(boxes)), boxes
        assert header_height(page) == 129
        if width == 900:
            shoot(page, url, tmp_path / "home-900.png")
    finally:
        page.close()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [1151, 1440])
def test_a_wide_screen_keeps_the_header_it_had(browser, live_server, shop, width, tmp_path):
    page = browser.new_page(viewport={"width": width, "height": 900})
    url = live_server.url + "/"
    header = page.locator(".v-header")
    try:
        page.goto(url)
        expect(page.locator(".v-header__main").get_by_role("link", name=name())).to_be_visible()
        expect(page.locator(".v-navline .v-support")).to_be_hidden()
        if width == 1440:
            shoot(page, url, tmp_path / "home-1440.png")
        # What this step added is out of the picture at this width: without it, the same pixels.
        # Both shots wait for the web font and hold animations, or a late font tells them apart.
        page.evaluate("document.fonts.ready")
        page.evaluate(
            "new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        before = header.screenshot(animations="disabled")
        page.evaluate(
            "document.querySelectorAll('.v-navline .v-support, .v-mobile-cats__faq')"
            ".forEach(added => added.remove())"
        )
        assert page.locator(".v-mobile-cats__faq").count() == 0
        page.evaluate("document.fonts.ready")
        page.evaluate(
            "new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        assert header.screenshot(animations="disabled") == before
    finally:
        page.close()


def test_the_footer_stops_at_the_handle(client, shop):
    """No other account writing to customers is confirmed, so the footer claims nothing beyond the handle and the support address."""
    body = client.get("/").content.decode()

    contact = re.search(r'<div class="v-footer__contact">(.*?)</div>', body, re.S).group(1)
    details = support.details()
    assert f"{details['telegram']}</bdi></a>" in contact, contact
    assert f'<a href="mailto:{details["email"]}">' in contact, contact
    assert contact.endswith(f'<bdi dir="ltr">{details["email"]}</bdi></a>'), contact
