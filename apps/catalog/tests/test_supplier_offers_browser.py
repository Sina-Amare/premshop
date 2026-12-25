"""Working through the offers list without leaving it, with a mouse, a keyboard and no script."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Browser, Locator, Page, expect

from apps.accounts.models import User
from apps.catalog import supplier_feed, supplier_offers_admin, supplier_watch
from apps.catalog.models import (
    Category,
    Plan,
    PlanSupplierLink,
    Product,
    SupplierItem,
    SupplierRefreshJob,
    SupplierSnapshot,
)
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_supplier_worker import _configure_primary
from apps.core import workers
from apps.core.tests.test_accessibility_browser import RUN_AXE, add_axe
from apps.core.tests.test_panel_session import browser_cookies

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

OpenPanel = Callable[..., Page]
OVERFLOW = "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
LONG_NAME = (
    "ChatGPT Plus Team Business workspace invitation, 1 month, full warranty, instant "
    "delivery-" + "unbroken" * 14
)
RUSSIAN = (
    "Гарантия 28 дней \N{WRAPPED PRESENT}\nВыдача сразу после оплаты \N{HIGH VOLTAGE SIGN}\N{VARIATION SELECTOR-16}\n"
    + "строка описания " * 90
)


def _product(name: str, slug: str, *, prices: tuple[int, ...] = (3_800_000,)) -> list[Plan]:
    category, _ = Category.objects.get_or_create(slug="ai-offers", defaults={"name": "هوش مصنوعی"})
    product = Product.objects.create(
        category=category,
        name=name,
        slug=slug,
        short_description="توضیح کوتاه.",
        delivery_type=Product.DeliveryType.READY_ACCOUNT,
        warranty=Product.Warranty.DAYS_28,
        status=Product.Status.ACTIVE,
    )
    return [
        Plan.objects.create(
            product=product,
            title=f"{row + 1} ماهه",
            duration_days=30 * (row + 1),
            cost_price=Decimal(1_000_000),
            sale_price=Decimal(price),
            input_type=Plan.InputType.NONE,
            telegram_required=False,
            sort_order=row,
        )
        for row, price in enumerate(prices)
    ]


def _offers(
    count: int = 1, *, key: str = "shop", name: str = "ChatGPT Plus 1M"
) -> list[SupplierItem]:
    now = timezone.now()
    supplier, _ = SupplierSnapshot.objects.get_or_create(
        key=key,
        defaults={
            "display_name": f"Shop {key}",
            "currency": "USD",
            "fetched_at": now,
            "items_synced_at": now,
        },
    )
    return [
        SupplierItem.objects.create(
            supplier=supplier,
            product_id=f"{key}-{index}",
            source_index=index,
            name=f"{name} #{index}" if count > 1 else name,
            search_text=f"{name.lower()} #{index} {key}-{index}",
            description="Ready account.",
            product_type="account",
            price_amount=Decimal(5 + index),
            price_currency="USD",
            usd_equivalent_price=Decimal(5 + index),
            stock_status="in_stock",
            available=10,
            section_key="chatgpt",
            warranty_bucket="days_28_plus",
            warranty_min_days=28,
        )
        for index in range(count)
    ]


def offers_url(**query: object) -> str:
    base = reverse("admin:catalog_product_supplier_offers")
    return f"{base}?{urlencode(query, doseq=True)}" if query else base


def row(page: Page, offer: SupplierItem) -> Locator:
    return page.locator(f"#offer-{offer.pk}")


def panel_of(page: Page, offer: SupplierItem) -> Locator:
    return row(page, offer).locator("[data-offer-panel]")


def address(page: Page) -> str:
    parts = urlsplit(page.url)
    return f"{parts.path}?{parts.query}" if parts.query else parts.path


def stay_here(page: Page) -> None:
    page.evaluate("() => { window.__here = true; }")


def still_here(page: Page) -> bool:
    return bool(page.evaluate("() => window.__here === true"))


def test_linking_keeps_the_place_and_leads_to_the_product_and_back(open_panel: OpenPanel) -> None:
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    offers = _offers(20)
    page = open_panel(offers_url(q="chatgpt", stock="in_stock", sort="price_asc"))
    here = address(page)
    stay_here(page)

    # Far down a filtered list, the row opens under the operator's hand.
    offer = offers[14]
    button = row(page, offer).locator(".offer__connect")
    button.scroll_into_view_if_needed()
    button.click()
    panel = panel_of(page, offer)
    expect(panel).to_be_visible()
    expect(button).to_have_attribute("aria-expanded", "true")
    top = row(page, offer).bounding_box()
    scrolled = page.evaluate("() => window.scrollY")
    assert scrolled > 200 and top is not None

    # The product of the same name is suggested, and one press links it.
    panel.locator(f'button[name="plan_id"][value="{plan.pk}"]').click()
    notice = panel_of(page, offer).locator(".offer-panel__notice")
    expect(notice).to_contain_text("ChatGPT Plus")
    expect(notice).to_be_focused()
    expect(row(page, offer).locator(".offer__linked")).to_contain_text("ChatGPT Plus")
    assert still_here(page) and address(page) == here
    assert page.evaluate("() => window.scrollY") == scrolled
    after = row(page, offer).bounding_box()
    assert after is not None and abs(after["y"] - top["y"]) < 1
    assert PlanSupplierLink.objects.filter(plan=plan, supplier_item=offer).exists()
    # The rows around it were not touched.
    expect(row(page, offers[13]).locator(".offer__connect")).to_be_visible()

    # On to the product, whose page leads back to this row of this list.
    panel_of(page, offer).locator("a", has_text="جزئیات محصول").click()
    page.wait_for_url(f"**{reverse('admin:catalog_product_change', args=[plan.product_id])}**")
    page.locator(f'a[href="{here}#offer-{offer.pk}"]:visible').first.click()
    page.wait_for_url(f"**{here}#offer-{offer.pk}")
    expect(row(page, offer)).to_be_in_viewport()
    expect(row(page, offer).locator(".offer__linked")).to_contain_text("ChatGPT Plus")
    expect(page.locator("#searchbar")).to_have_value("chatgpt")


def test_the_way_back_finds_the_place_of_a_row_that_left_the_list(open_panel: OpenPanel) -> None:
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    offers = _offers(20)
    page = open_panel(offers_url(q="chatgpt", linked="unlinked", sort="price_asc"))
    offer, following = offers[14], offers[15]
    row(page, offer).locator(".offer__connect").click()
    panel_of(page, offer).locator(f'button[name="plan_id"][value="{plan.pk}"]').click()
    expect(panel_of(page, offer).locator(".offer-panel__notice")).to_be_visible()
    product = f"**{reverse('admin:catalog_product_change', args=[plan.product_id])}**"
    panel_of(page, offer).locator("a", has_text="جزئیات محصول").click()
    page.wait_for_url(product)
    # Browser Back reloads the list, and the linked offer is no longer among the unlinked.
    page.go_back()
    expect(row(page, offer)).to_have_count(0)
    page.go_forward()
    page.wait_for_url(product)
    page.locator(f'a[href$="#offer-{offer.pk}"]:visible').first.click()
    page.wait_for_url(f"**#offer-{following.pk}")
    expect(row(page, following)).to_be_in_viewport()
    page.reload()
    expect(row(page, following)).to_be_in_viewport()


def test_the_panel_is_worked_from_the_keyboard(open_panel: OpenPanel) -> None:
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    [offer] = _offers()
    page = open_panel(offers_url())
    opener = row(page, offer).locator(".offer__connect")
    expect(opener).to_have_attribute("role", "button")
    expect(opener).to_have_attribute("aria-expanded", "false")

    # A button opens with either key, and Escape gives the focus back to it.
    opener.focus()
    opener.press("Enter")
    panel = panel_of(page, offer)
    expect(panel).to_be_visible()
    # The answer redraws the button itself, and the keyboard stays on it.
    expect(opener).to_be_focused()
    expect(opener).to_have_attribute("aria-expanded", "true")
    opener.press("Escape")
    expect(panel).to_be_hidden()
    expect(opener).to_be_focused()
    expect(opener).to_have_attribute("aria-expanded", "false")
    opener.press("Enter")
    expect(panel).to_be_visible()
    choice = panel.locator(f'button[value="{plan.pk}"]')
    choice.focus()
    choice.press("Escape")
    expect(panel).to_be_hidden()
    focused = page.evaluate(
        "(id) => document.activeElement.closest('[data-offer]')?.id === id", f"offer-{offer.pk}"
    )
    assert focused, "Escape lost the operator's place"
    opener.focus()
    opener.press(" ")
    expect(panel).to_be_visible()
    assert page.evaluate("() => window.scrollY") == 0, "the space bar scrolled the page"

    # In a search with something typed, Escape is the search's own key.
    search = panel.locator('input[name="plan_q"]')
    search.fill("chatgpt")
    search.press("Escape")
    expect(panel).to_be_visible()

    choice.focus()
    choice.press("Enter")
    expect(panel_of(page, offer).locator(".offer-panel__notice")).to_be_focused()
    # The next stop after the message is the panel's first control, not the top of the page.
    page.keyboard.press("Tab")
    assert page.evaluate("() => Boolean(document.activeElement.closest('[data-offer-panel]'))")
    panel_of(page, offer).locator("[data-offer-close]").press("Enter")
    expect(panel_of(page, offer)).to_be_hidden()


def test_a_plan_is_found_by_typing_in_the_panel(open_panel: OpenPanel) -> None:
    _product("ChatGPT Plus", "chatgpt-plus")
    [spotify] = _product("Spotify Premium", "spotify-premium")
    [offer] = _offers()
    page = open_panel(offers_url())
    stay_here(page)
    row(page, offer).locator(".offer__connect").click()
    panel = panel_of(page, offer)
    results = panel.locator("[data-plan-results]")
    expect(results).to_contain_text("ChatGPT Plus")
    expect(results).to_have_attribute("aria-live", "polite")

    search = panel.locator('input[name="plan_q"]')
    search.press_sequentially("spotify", delay=20)
    expect(results).to_contain_text("Spotify Premium")
    expect(results).not_to_contain_text("ChatGPT Plus")
    expect(search).to_be_focused()
    assert "plan_q" not in page.url, "the panel's search is not a filter of the list"

    search.fill("چیزی که نیست")
    expect(results).to_contain_text("محصولی با این نام در فروشگاه پیدا نکردیم.")
    expect(results.locator("a")).to_have_attribute(
        "href", re.compile(rf"^{re.escape(reverse('admin:catalog_product_add'))}\?return_to=")
    )
    search.fill("spotify")
    results.locator(f'button[value="{spotify.pk}"]').click()
    expect(row(page, offer).locator(".offer__linked")).to_contain_text("Spotify Premium")
    assert still_here(page)


def test_links_are_confirmed_reordered_and_removed_in_the_panel(open_panel: OpenPanel) -> None:
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    first, second = _offers(2)
    # It is activated on the customer's own account, and the plan asks the customer for nothing.
    SupplierItem.objects.filter(pk=second.pk).update(purchase_requirements={"customer_email": True})
    supplier_watch.add_plan_link(plan.pk, first.pk)
    page = open_panel(offers_url())
    stay_here(page)
    row(page, second).locator(".offer__connect").click()
    panel_of(page, second).locator(f'button[value="{plan.pk}"]').click()

    card = panel_of(page, second).locator(".link-card")
    expect(card).to_contain_text("تأمین‌کننده‌ی جایگزین پلن")
    # What differs is said beside the button that accepts it; the whole table is one press away.
    expect(card.locator(".link-card__issues")).to_contain_text("روی اکانت خود مشتری فعال می‌شود")
    expect(card.locator("table")).to_be_hidden()
    card.get_by_role("button", name="تأیید با همین تفاوت").click()
    expect(panel_of(page, second).locator(".offer-panel__notice")).to_contain_text("تأیید شد")
    expect(row(page, second).locator(".offer__linked")).to_contain_text("آماده")
    expect(card.get_by_role("button", name="تأیید با همین تفاوت")).to_have_count(0)

    card.get_by_role("button", name="انتخاب به‌عنوان اصلی").click()
    expect(card).to_contain_text("تأمین‌کننده‌ی اصلی پلن")
    assert PlanSupplierLink.objects.get(supplier_item=second).priority == 1

    # Another plan is added without losing the first, with the focus in the search for it.
    panel_of(page, second).locator("[data-offer-swap]").click()
    expect(panel_of(page, second).locator('input[name="plan_q"]')).to_be_focused()
    expect(card).to_have_count(1)
    expect(panel_of(page, second).locator(".plan-option--linked")).to_have_count(1)

    card.get_by_role("button", name="حذف اتصال").click()
    expect(card).to_have_count(0)
    expect(row(page, second).locator(".offer__connect")).to_be_visible()
    assert not PlanSupplierLink.objects.filter(supplier_item=second).exists()
    assert still_here(page) and address(page) == offers_url()


def test_a_plan_in_hand_is_supplied_in_one_press_and_the_next_one_follows(
    open_panel: OpenPanel,
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    first, second = _product("ChatGPT Plus", "chatgpt-plus", prices=(1_000_000, 550_000))
    cheap, dear = _offers(2)
    page = open_panel(offers_url(plan=first.pk))
    here = address(page)
    stay_here(page)
    bar = page.locator("#supply-plan-bar")
    expect(bar).to_contain_text("ChatGPT Plus")
    expect(bar).to_contain_text("بدون تأمین‌کننده")
    expect(page.locator("#searchbar")).to_have_value("ChatGPT Plus")
    margin = row(page, cheap).locator("[data-supplier-margin]")
    expect(margin).to_have_text(re.compile("۵۰۰,۰۰۰ تومان"))
    expect(margin).to_have_attribute("data-tone", "done")

    # A rate being typed moves the estimate and the profit together, down to a loss.
    page.locator(".supply-rate > summary").click()
    page.locator("#supplier-usdt-rate").fill("300000")
    expect(margin).to_have_attribute("data-tone", "problem")
    expect(margin).to_have_text(re.compile("۵۰۰,۰۰۰ تومان"))
    expect(row(page, cheap).locator("[data-supplier-estimate]")).to_have_text("۱,۵۰۰,۰۰۰ تومان")
    page.locator("#supplier-usdt-rate").fill("")
    expect(margin).to_be_hidden()
    page.locator(".supply-rate > summary").click()

    row(page, cheap).get_by_role("button", name="اتصال به این پلن").click()
    expect(row(page, cheap).locator(".offer__linked")).to_contain_text("ChatGPT Plus")
    expect(bar).to_contain_text("Shop shop")
    assert still_here(page) and address(page) == here
    assert PlanSupplierLink.objects.get().plan_id == first.pk
    # A backup from the same list is one more press.
    expect(row(page, dear).get_by_role("button", name="اتصال به این پلن")).to_be_visible()

    bar.get_by_role("link", name="پلن بعدی بدون تأمین‌کننده").click()
    page.wait_for_url(f"**plan={second.pk}**")
    expect(bar).to_contain_text(second.title)
    expect(row(page, cheap).get_by_role("button", name="اتصال به این پلن")).to_be_visible()
    bar.get_by_role("link", name="پایان انتخاب").click()
    page.wait_for_url(lambda url: "plan=" not in url)
    expect(bar).to_have_count(0)


def test_a_search_moves_everything_on_the_page_that_depends_on_it(open_panel: OpenPanel) -> None:
    _offers(3)
    _offers(1, key="other", name="Claude Pro 1M")
    SupplierItem.objects.filter(supplier__key="other").update(section_key="claude")
    page = open_panel(offers_url())
    # Every offer, ChatGPT, Claude: the board counts what the filters leave.
    sections = page.locator(".offer-sections__count")
    expect(sections).to_have_text(["۴", "۳", "۱"])
    said = page.locator("[data-offer-announce]").element_handle()
    page.locator("#searchbar").fill("claude")
    expect(page.locator("article.offer")).to_have_count(1)
    # The same region says each new number; one that is replaced with its text is not read out.
    expect(page.locator("[data-offer-announce]")).to_have_text("۱ پیشنهاد پیدا شد")
    assert said.evaluate("(node) => node.isConnected"), "the region was replaced"
    # One section is left, so there is nothing to choose between.
    expect(sections).to_have_count(0)
    # The rate and the refresh lead back to the list as it is filtered now.
    for field in page.locator("input[data-list-url]").all():
        expect(field).to_have_value(offers_url(q="claude"))

    # A link to a place on the page is not another page of the list.
    stay_here(page)
    page.evaluate("() => { window.location.hash = 'offer-results'; }")
    page.go_back()
    page.wait_for_url("**?q=claude")
    assert still_here(page)


def test_a_suppliers_sections_open_in_place_and_are_found_open_again(
    open_panel: OpenPanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supplier_offers_admin, "PAGE_SIZE", 3)
    monkeypatch.setattr(supplier_offers_admin, "OPEN_AT_ONCE", 3)
    offers = _offers(6)
    SupplierItem.objects.filter(pk__in=[offer.pk for offer in offers[3:]]).update(
        section_key="claude"
    )
    own_page = reverse("admin:catalog_product_supplier_detail", args=[offers[0].supplier.key])
    page = open_panel(own_page)
    stay_here(page)
    first, second = page.locator("details.offer-group").all()
    expect(first).to_have_attribute("open", "")
    expect(page.locator("article.offer")).to_have_count(3)

    # The closed one says what it holds, brings its rows when it is opened, and is remembered.
    line = second.locator("summary")
    expect(line).to_contain_text("Claude")
    expect(line).to_contain_text("۳ پیشنهاد")
    line.press("Enter")
    expect(second.locator("article.offer")).to_have_count(3)
    assert still_here(page)
    page.wait_for_function("location.search.includes('open=chatgpt&open=claude')")

    # A row that came later opens like the others, and leads back to its own open section.
    offer = offers[4]
    row(page, offer).locator(".offer__connect").click()
    expect(panel_of(page, offer)).to_be_visible()

    line.press("Enter")
    first.locator("summary").press("Enter")
    page.wait_for_function("location.search === '?open='")
    page.reload()
    expect(page.locator("details.offer-group[open]")).to_have_count(0)
    page.get_by_role("link", name="باز کردن همه‌ی بخش‌ها").click()
    expect(page.locator("details.offer-group[open]")).to_have_count(2)
    expect(page.locator("article.offer:visible")).to_have_count(6)


@pytest.mark.parametrize("width", [1440, 390])
def test_the_browsers_back_lands_on_the_offer_that_was_left(
    open_panel: OpenPanel, width: int
) -> None:
    # Names of different length make rows of different height, so no guess of it fits them all.
    for index, offer in enumerate(_offers(40)):
        offer.name = "ChatGPT Plus " + "one month private account " * (index % 5)
        offer.save(update_fields=["name"])
    page = open_panel(offers_url(), width=width)
    in_view = """() => {
        const rows = [...document.querySelectorAll('[data-offer]')];
        const row = rows.find((node) => node.getBoundingClientRect().bottom > 200);
        return [row.id, Math.round(row.getBoundingClientRect().top)];
    }"""
    page.mouse.move(width / 2, 400)
    for _ in range(30):
        page.mouse.wheel(0, 100)
        page.wait_for_timeout(20)
    page.wait_for_timeout(300)
    offer_left, top_left = page.evaluate(in_view)
    assert page.evaluate("() => window.scrollY") > 1500

    page.goto(page.url.split("/admin/")[0] + reverse("admin:catalog_plan_changelist"))
    page.go_back(wait_until="load")
    page.wait_for_timeout(300)
    offer_found, top_found = page.evaluate(in_view)
    assert offer_found == offer_left
    assert abs(top_found - top_left) <= 2


@pytest.mark.parametrize("width", [390, 1440])
def test_offers_are_compared_by_filters_in_view_and_by_ticking_them(
    open_panel: OpenPanel, width: int
) -> None:
    first, second, _third = _offers(3)
    [yearly] = _offers(key="other", name="ChatGPT Plus 1 year")
    SupplierItem.objects.filter(pk=yearly.pk).update(section_key="claude", duration_days=365)
    page = open_panel(offers_url(), width=width)
    stay_here(page)
    length = page.locator("#supplier-length")
    if width < 768:
        expect(length).to_be_hidden()
        page.locator(".offer-more > summary").click()
    length.select_option("year")
    expect(page.locator("article.offer")).to_have_count(1)
    assert address(page) == offers_url(length="year")
    page.locator(".offer-chips a, .offer-chip").first.click()
    expect(page.locator("article.offer")).to_have_count(4)
    expect(length).to_have_value("all")

    # «همه» is one list, whose rows can be ticked and put beside each other.
    if width < 768:
        page.locator("[data-offer-show]").click()
    page.locator('[data-offer-section="all"]').click()
    page.wait_for_url("**section=all**")
    compare = page.locator("#offer-pick button")
    expect(compare).to_be_hidden()
    for item in (yearly, first):
        row(page, item).locator(".offer__pick").click()
    expect(compare).to_be_in_viewport()
    assert page.evaluate(OVERFLOW) <= 1
    compare.click()
    expect(page.locator("article.offer")).to_have_count(2)
    expect(row(page, second)).to_have_count(0)
    # Going to an offer and back keeps them.
    picked = page.url
    row(page, first).locator(".offer__name a").click()
    page.reload()
    assert page.url == picked
    expect(page.locator("article.offer")).to_have_count(2)


def test_the_word_all_is_searched_like_any_other(open_panel: OpenPanel) -> None:
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    _offers(3)
    [found] = _offers(key="other", name="Adobe All Apps")
    page = open_panel(offers_url())
    page.locator("#searchbar").fill("all")
    expect(page.locator("article.offer")).to_have_count(1)
    expect(row(page, found)).to_be_visible()
    assert address(page) == offers_url(q="all")
    page.goto(page.url.split("/admin/")[0] + offers_url(plan=plan.pk))
    page.locator("#searchbar").fill("all")
    expect(page.locator("article.offer")).to_have_count(1)
    assert parse_qs(urlsplit(page.url).query) == {"plan": [str(plan.pk)], "q": ["all"]}


def _inside(page: Page, node: Locator) -> bool:
    box, size = node.bounding_box(), page.viewport_size
    assert box is not None and size is not None
    return box["y"] >= 0 and box["y"] + box["height"] <= size["height"]


def test_on_a_phone_every_answer_and_the_next_step_are_on_the_screen(
    open_panel: OpenPanel,
) -> None:
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    offers = _offers(6)
    SupplierItem.objects.update(
        description="A long text. " * 120, purchase_requirements={"customer_email": True}
    )
    page = open_panel(offers_url(), width=390, height=844)
    offer = offers[2]
    row(page, offer).locator(".offer__connect").click()
    # The panel opens where its question can be read, not under the end of the screen.
    choice = panel_of(page, offer).locator(f'button[value="{plan.pk}"]')
    expect(choice).to_be_in_viewport()
    choice.click()

    notice = panel_of(page, offer).locator("[data-panel-focus]")
    ways = panel_of(page, offer).locator("[data-panel-ways]")
    expect(notice).to_be_focused()
    assert _inside(page, notice) and _inside(page, ways)
    expect(ways.get_by_role("link", name="جزئیات محصول")).to_be_visible()

    panel_of(page, offer).get_by_role("button", name="تأیید با همین تفاوت").click()
    expect(notice).to_contain_text("تأیید شد")
    assert _inside(page, notice) and _inside(page, ways), "after confirming"

    # On to the next offer: this one closes and the next has its button ready.
    ways.get_by_role("button", name="پیشنهاد بعدی").click()
    expect(panel_of(page, offer)).to_be_hidden()
    following = row(page, offers[3]).locator(".offer__connect")
    expect(following).to_be_focused()
    assert _inside(page, following)

    row(page, offer).locator(".offer__linked").click()
    remove = panel_of(page, offer).get_by_role("button", name="حذف اتصال")
    remove.scroll_into_view_if_needed()
    remove.click()
    expect(notice).to_contain_text("حذف شد")
    assert _inside(page, notice), "after removing"

    # The last row has no next one, so it does not offer it.
    last = row(page, offers[5])
    last.locator(".offer__connect").click()
    panel_of(page, offers[5]).locator(f'button[value="{plan.pk}"]').click()
    expect(last.locator(".offer__linked")).to_be_visible()
    expect(panel_of(page, offers[5]).locator("[data-offer-next]")).to_be_hidden()


def test_a_change_empties_the_other_panels_that_still_show_what_was(
    open_panel: OpenPanel,
) -> None:
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    first, second = _offers(2)
    page = open_panel(offers_url())
    row(page, first).locator(".offer__connect").click()
    expect(panel_of(page, first).locator(".plan-option")).not_to_contain_text("تأمین‌کننده دارد")
    row(page, second).locator(".offer__connect").click()
    panel_of(page, second).locator(f'button[value="{plan.pk}"]').click()
    expect(row(page, second).locator(".offer__linked")).to_be_visible()
    expect(panel_of(page, first)).to_have_count(0)
    expect(row(page, first).locator(".offer__connect")).to_have_attribute("aria-expanded", "false")
    row(page, first).locator(".offer__connect").click()
    expect(panel_of(page, first).locator(".plan-option")).to_contain_text("۱ تأمین‌کننده دارد")


def test_the_next_plan_is_worked_from_the_keyboard_without_the_menu(
    open_panel: OpenPanel,
) -> None:
    first, second = _product("ChatGPT Plus", "chatgpt-plus", prices=(1_000_000, 550_000))
    [offer] = _offers()
    page = open_panel(offers_url(plan=first.pk))
    row(page, offer).get_by_role("button", name="اتصال به این پلن").press("Enter")
    ways = panel_of(page, offer).locator("[data-panel-ways]")
    ways.get_by_role("link", name="پلن بعدی بدون تأمین‌کننده").press("Enter")
    page.wait_for_url(f"**plan={second.pk}**")
    connect = row(page, offer).get_by_role("button", name="اتصال به این پلن")
    expect(page.locator("#offer-results")).to_be_focused()
    for _press in range(6):
        page.keyboard.press("Tab")
        if connect.evaluate("(node) => node === document.activeElement"):
            break
    expect(connect).to_be_focused()


def test_the_next_plan_is_one_that_has_something_to_connect(open_panel: OpenPanel) -> None:
    [first] = _product("ChatGPT Plus", "chatgpt-plus")
    _product("Mastodon", "mastodon")
    [netflix] = _product("Netflix", "netflix")
    _offers()
    _offers(key="films", name="Netflix Premium 1M")
    page = open_panel(offers_url(plan=first.pk))
    facts = page.locator(".plan-bar__facts")
    expect(facts).to_contain_text(
        "۲ پلن دیگر تأمین‌کننده ندارد و برای ۱ تای آن‌ها پیشنهاد هم‌نام پیدا کرده‌ایم"
    )
    page.locator(".plan-bar__next").click()
    page.wait_for_url(f"**plan={netflix.pk}**")
    expect(page.locator("article.offer")).to_have_count(1)


@pytest.mark.parametrize("touch", [False, True])
def test_with_nothing_to_suggest_the_product_search_is_ready_to_type(
    open_panel: OpenPanel, touch: bool
) -> None:
    """On a touch screen the keyboard would cover the panel, so there the box is not focused."""
    _product("Notion", "notion")
    [offer] = _offers(name="Hotmail Trust")
    page = open_panel(offers_url())
    if touch:
        page.evaluate("""() => {
            const real = window.matchMedia.bind(window);
            window.matchMedia = (query) => query === '(hover: hover)' ? { matches: false } : real(query);
        }""")
    row(page, offer).get_by_role("button", name="اتصال به پلن").click()
    search = panel_of(page, offer).get_by_role("searchbox")
    expect(search).to_have_accessible_description(
        re.compile("محصول هم‌نامی در فروشگاه پیدا نکردیم")
    )
    if touch:
        expect(search).not_to_be_focused()
        return
    expect(search).to_be_focused()
    page.keyboard.type("notion")
    expect(panel_of(page, offer).locator("button.plan-option")).to_have_count(1)


@pytest.mark.parametrize("width", [390, 1440])
def test_open_filters_wait_for_a_press_and_say_how_many_offers_they_leave(
    open_panel: OpenPanel, width: int
) -> None:
    _offers(3)
    page = open_panel(offers_url(stock="available"), width=width)
    more = page.locator("[data-offer-more]")
    expect(more).not_to_have_attribute("open", "")
    expect(page.locator("article.offer").first).to_be_in_viewport()
    more.locator("summary").click()
    page.locator("#supplier-min-usd").fill("6")
    page.locator("#supplier-min-usd").press("Tab")
    expect(page.locator("article.offer")).to_have_count(2)
    # Changing a filter leaves the box as it is.
    expect(more).to_have_attribute("open", "")
    show = page.locator("[data-offer-show]")
    if width >= 768:
        expect(show).to_be_hidden()
        return
    expect(show).to_have_text("نمایش ۲ پیشنهاد")
    show.click()
    expect(more).not_to_have_attribute("open", "")
    expect(page.locator("article.offer").first).to_be_in_viewport()


def test_the_rate_goes_away_like_a_menu_and_keeps_what_was_typed(open_panel: OpenPanel) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    _offers(2)
    page = open_panel(offers_url())
    box, rate = page.locator(".supply-rate"), page.locator("#supplier-usdt-rate")
    summary = box.locator("summary")
    summary.click()
    expect(rate).to_be_visible()
    page.keyboard.press("Escape")
    expect(rate).to_be_hidden()
    expect(summary).to_be_focused()

    summary.press("Enter")
    page.locator("#searchbar").focus()
    expect(rate).to_be_hidden()
    summary.click()
    page.locator(".supply-head__state").click()
    expect(rate).to_be_hidden()

    # The estimates in the list follow a rate that is being typed, so it stays in sight.
    summary.click()
    rate.fill("300000")
    page.locator(".supply-head__state").click()
    expect(rate).to_be_visible()
    estimate = page.locator("[data-supplier-estimate]").first
    expect(estimate).to_have_text("۱,۵۰۰,۰۰۰ تومان")
    rate.press("Escape")
    expect(rate).to_be_hidden()
    expect(estimate).to_have_text("۵۰۰,۰۰۰ تومان")


@pytest.mark.parametrize("busy", ["an open offer", "a typed rate", ""])
def test_a_finished_refresh_never_takes_the_work_in_progress(
    open_panel: OpenPanel, busy: str
) -> None:
    _product("ChatGPT Plus", "chatgpt-plus")
    [offer] = _offers()
    SupplierRefreshJob.objects.create(
        supplier=offer.supplier,
        token="tok-busy",  # noqa: S106
        status=SupplierRefreshJob.Status.RUNNING,
    )
    page = open_panel(offers_url(q="chatgpt"))
    waiting = {"active_count": 1, "queued_count": 0, "running_count": 1, "suppliers": []}
    done = {"active_count": 0, "queued_count": 0, "running_count": 0, "suppliers": []}
    answer = waiting
    page.route("**/suppliers/status/**", lambda route: route.fulfill(json=answer))
    stay_here(page)
    if busy == "an open offer":
        row(page, offer).locator(".offer__connect").click()
        search = panel_of(page, offer).locator('input[name="plan_q"]')
        search.fill("chatgpt")
        page.locator("body").evaluate("() => document.activeElement.blur()")
    elif busy:
        page.locator(".supply-rate > summary").click()
        page.locator("#supplier-usdt-rate").fill("300000")
    answer = done
    if not busy:
        page.wait_for_function("() => window.__here !== true", timeout=15_000)
        assert address(page) == offers_url(q="chatgpt")
        return
    fresh = page.locator("[data-supplier-show-fresh]")
    expect(fresh).to_be_visible(timeout=15_000)
    expect(page.locator("[data-supplier-job-banner]")).to_have_text("به‌روزرسانی تمام شد.")
    assert still_here(page)
    if busy == "an open offer":
        expect(search).to_have_value("chatgpt")
    else:
        expect(page.locator("#supplier-usdt-rate")).to_have_value("300000")
    SupplierRefreshJob.objects.update(status=SupplierRefreshJob.Status.SUCCEEDED)
    fresh.click()
    page.wait_for_function("() => window.__here !== true")
    assert address(page) == offers_url(q="chatgpt")


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("place", ["offers", "directory"])
def test_the_head_keeps_its_height_while_a_refresh_waits_and_runs(
    open_panel: OpenPanel, settings: Any, place: str, width: int
) -> None:
    """The progress stood beside the button, and what is under it moved down and up again."""
    _configure_primary(settings)
    jobs, status = SupplierRefreshJob.objects, SupplierRefreshJob.Status
    for key in ("primary", "second"):
        [offer] = _offers(key=key)
        jobs.create(supplier=offer.supplier, token=f"job-{key}", batch_id="a" * 32)
    here = offers_url() if place == "offers" else reverse("admin:catalog_product_supplier")
    page = open_panel(here, width=width)
    head, progress = page.locator(".supply-head"), page.locator("[data-supplier-job-banner]")
    refresh_all = page.locator(".supply-refresh form").first
    expect(progress).to_have_text("۲ فهرست در صف")
    expect(refresh_all).to_be_hidden()
    waiting = head.bounding_box()
    jobs.filter(supplier__key="primary").update(status=status.SUCCEEDED)
    jobs.filter(supplier__key="second").update(status=status.RUNNING)
    expect(progress).to_have_text("در حال به‌روزرسانی · ۱ از ۲ انجام شد", timeout=15_000)
    expect(page.locator("[data-supplier-progress]")).to_be_visible()
    assert head.bounding_box() == waiting
    jobs.all().delete()
    page.goto(page.url)
    expect(refresh_all).to_be_visible()
    expect(progress).to_be_hidden()
    assert head.bounding_box() == waiting


@pytest.mark.parametrize("place", ["offers", "directory"])
def test_the_result_of_a_refresh_is_read_out_and_told_once(
    open_panel: OpenPanel, settings: Any, place: str
) -> None:
    """The page brings the new list by itself, so nobody pressed anything for what it says."""
    _configure_primary(settings)
    batch, status = "a" * 32, SupplierRefreshJob.Status
    for key in ("primary", "second"):
        [offer] = _offers(key=key)
        SupplierRefreshJob.objects.create(
            supplier=offer.supplier, token=f"job-{key}", batch_id=batch, status=status.RUNNING
        )
    here = offers_url() if place == "offers" else reverse("admin:catalog_product_supplier")
    page = open_panel(f"{here}?batch={batch}")
    expect(page.locator("[data-supplier-job-banner]")).to_have_text(
        "در حال به‌روزرسانی · ۰ از ۲ انجام شد"
    )
    stay_here(page)
    jobs = SupplierRefreshJob.objects
    jobs.filter(supplier__key="primary").update(status=status.SUCCEEDED)
    jobs.filter(supplier__key="second").update(status=status.FAILED)
    page.wait_for_function("() => window.__here !== true", timeout=15_000)
    told = page.locator("[role=status] > [data-panel-messages]")
    expect(told).to_contain_text("به‌روزرسانی تمام شد. ۱ فهرست به‌روز شد و ۱ فهرست به‌روز نشد.")
    expect(page.locator("[data-supplier-job-banner]")).to_be_hidden()
    assert address(page) == here
    page.reload()
    expect(page.locator("[data-panel-messages]")).to_have_count(0)


def _off_supply_page(open_panel: OpenPanel, settings: Any, place: str) -> Page:
    """A supply page opened while the program that reads the lists is off. The test moves the
    page's clock, so nobody waits for its next look at the refreshes."""
    _configure_primary(settings)
    cache.clear()
    own_page = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"})
    directory = reverse("admin:catalog_product_supplier")
    page = open_panel({"offers": offers_url(), "supplier": own_page, "directory": directory}[place])
    page.clock.install()
    page.reload()
    stay_here(page)
    return page


def _next_look(page: Page) -> None:
    with page.expect_response("**/suppliers/status/**"):
        page.clock.run_for(10_500)


@pytest.mark.parametrize(
    "place,waits,moves",
    [
        ("offers", "۱ فهرست در صف", "در حال به‌روزرسانی · ۰ از ۱ انجام شد"),
        ("directory", "۱ فهرست در صف", "در حال به‌روزرسانی · ۰ از ۱ انجام شد"),
        # One supplier's page follows its own list, so there is nothing to count.
        ("supplier", "", "در حال دریافت"),
    ],
)
def test_the_notice_stands_in_place_of_the_progress_until_the_program_is_back(
    open_panel: OpenPanel, settings: Any, place: str, waits: str, moves: str
) -> None:
    """«۰ از ۲۹ انجام شد» stood there for ever, and nothing said that nobody read the lists."""
    [offer] = _offers(key="primary")
    job = SupplierRefreshJob.objects.create(
        supplier=offer.supplier, token="waits", batch_id="a" * 32  # noqa: S106
    )
    page = _off_supply_page(open_panel, settings, place)
    notice = page.locator("[data-updates-off]")
    progress = page.locator("[data-supplier-job-banner]")
    # As the page was drawn, and as its next looks at the refresh leave it.
    for _ in range(3):
        expect(notice).to_be_visible()
        expect(progress).to_be_visible(visible=bool(waits))
        if waits:
            expect(progress).to_have_text(waits)
        _next_look(page)
    workers.mark_seen(workers.SUPPLIERS)
    SupplierRefreshJob.objects.filter(pk=job.pk).update(status=SupplierRefreshJob.Status.RUNNING)
    _next_look(page)
    expect(notice).to_be_hidden()
    expect(progress).to_be_visible()
    expect(progress).to_have_text(moves)
    assert still_here(page)


@pytest.mark.parametrize("place", ["offers", "supplier"])
def test_a_refresh_asked_for_elsewhere_while_the_program_was_off_never_takes_what_is_typed(
    open_panel: OpenPanel, settings: Any, place: str
) -> None:
    """Nothing was in the queue when the page opened, so it had neither a progress to show nor a
    button for the new list: it loaded itself again over the rate being typed."""
    [offer] = _offers(key="primary")
    page = _off_supply_page(open_panel, settings, place)
    page.locator(".supply-rate > summary").click()
    rate = page.locator("#supplier-usdt-rate")
    rate.fill("300000")
    SupplierRefreshJob.objects.create(supplier=offer.supplier, token="later")  # noqa: S106
    _next_look(page)
    workers.mark_seen(workers.SUPPLIERS)
    _next_look(page)
    expect(page.locator("[data-supplier-job-banner]")).to_be_visible()
    SupplierRefreshJob.objects.update(status=SupplierRefreshJob.Status.SUCCEEDED)
    _next_look(page)
    expect(page.locator("[data-supplier-show-fresh]")).to_be_visible()
    assert still_here(page)
    expect(rate).to_have_value("300000")


@pytest.mark.parametrize("place", ["offers", "supplier", "directory"])
def test_a_page_that_lost_the_status_says_why_it_offers_another_look(
    open_panel: OpenPanel, settings: Any, place: str
) -> None:
    """With the program off and nothing in the queue «بررسی دوباره» stood alone."""
    _offers(key="primary")
    page = _off_supply_page(open_panel, settings, place)
    progress = page.locator("[data-supplier-job-banner]")
    again = page.locator("[data-supplier-poll-retry]")
    lost = "**/suppliers/status/**"
    page.route(lost, lambda route: route.fulfill(status=503))
    for _ in range(3):
        expect(progress).to_be_hidden()
        _next_look(page)
    expect(again).to_be_visible()
    expect(progress).to_be_visible()
    expect(progress).to_contain_text("صفحه را دوباره باز کنید تا وضعیت جدید را ببینید.")
    page.unroute(lost)
    with page.expect_response(lost):
        again.click()
    expect(progress).to_be_hidden()
    expect(again).to_be_hidden()


def test_a_suppliers_page_waits_for_its_own_list_alone(
    open_panel: OpenPanel, settings: Any
) -> None:
    """It loaded itself again once another supplier's refresh was over."""
    _offers(key="primary")
    [other] = _offers(key="other")
    page = _off_supply_page(open_panel, settings, "supplier")
    SupplierRefreshJob.objects.create(supplier=other.supplier, token="theirs")  # noqa: S106
    _next_look(page)
    workers.mark_seen(workers.SUPPLIERS)
    _next_look(page)
    expect(page.locator("[data-updates-off]")).to_be_hidden()
    expect(page.locator("[data-supplier-job-banner]")).to_be_hidden()
    page.clock.run_for(10_500)
    assert still_here(page)


@pytest.mark.parametrize("width", [390, 1440])
def test_an_ordinary_list_passes_axe_with_short_names(open_panel: OpenPanel, width: int) -> None:
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    _offers(4)
    _offers(3, key="other", name="Grok")
    page = open_panel(offers_url(), width=width)
    site = page.url.split("/admin/")[0]
    supplier = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "other"})
    for url in (offers_url(), offers_url(plan=plan.pk), supplier):
        page.goto(site + url)
        assert page.locator("article.offer").count() >= 3
        add_axe(page)
        result = page.evaluate(RUN_AXE)
        assert result["passes"], "axe checked nothing"
        assert [
            (violation["id"], [node["target"] for node in violation["nodes"]][:3])
            for violation in result["violations"]
        ] == [], url
        # The rule that names a target's size is not in every set, so it is measured as well.
        low = page.locator(".offer__name a").evaluate_all(
            "(links) => links.filter((a) => a.getBoundingClientRect().height < 24).length"
        )
        assert low == 0, url


def test_a_session_that_ended_leads_to_the_login_page_and_back(open_panel: OpenPanel) -> None:
    [offer] = _offers()
    login = reverse("admin:login")
    page = open_panel(offers_url(q="chatgpt"))
    Session.objects.all().delete()
    row(page, offer).locator(".offer__connect").click()
    page.wait_for_url(f"**{login}**")
    assert str(offer.pk) in parse_qs(urlsplit(page.url).query)["next"][0]
    expect(page.locator("[data-offer]")).to_have_count(0)


def _try_in_vain(retry: Locator, failure: Locator) -> None:
    """Press the retry and wait until the next refusal has put a sentence of its own there."""
    failure.evaluate("(note) => { note.dataset.read = 'yes'; }")
    retry.press("Enter")
    expect(failure).not_to_have_attribute("data-read", "yes")


@pytest.mark.parametrize("how", ["the connection drops", "the server is busy"])
def test_a_failed_search_keeps_the_work_and_says_so(open_panel: OpenPanel, how: str) -> None:
    """The page loaded the address in the browser instead: a rate typed but not saved was gone,
    and with the connection down so was the page."""
    supplier_feed.save_shared_usdt_rate(100_000)
    offer, *_rest = _offers(3)
    _offers(1, key="other", name="Spotify 1M")
    page = open_panel(offers_url())
    row(page, offer).locator(".offer__connect").click()
    expect(panel_of(page, offer)).to_be_visible()
    page.locator(".supply-rate summary").click()
    page.locator("#supplier-usdt-rate").fill("300000")
    stay_here(page)

    lists = re.compile(r"/offers/\?")
    page.route(
        lists,
        lambda route: (
            route.abort() if how == "the connection drops" else route.fulfill(status=503)
        ),
    )
    search, failure = page.locator("#searchbar"), page.locator("[data-offer-list-failure]")
    search.fill("spotify")
    expect(failure).to_have_attribute("role", "alert")
    expect(failure).to_contain_text("فهرست زیر همان قبلی است")
    assert still_here(page) and address(page) == offers_url()
    expect(page.locator("#supplier-usdt-rate")).to_have_value("300000")
    expect(panel_of(page, offer)).to_be_visible()
    expect(search).to_have_value("spotify")
    expect(page.locator("[data-offer-results]")).not_to_have_attribute("aria-busy", "true")

    # Refused once more, there is still one sentence and the keyboard is still on its button.
    retry = failure.get_by_role("link", name="تلاش دوباره")
    _try_in_vain(retry, failure)
    expect(retry).to_be_focused()
    expect(failure).to_have_count(1)

    page.unroute(lists)
    retry.press("Enter")
    expect(page.locator("[data-offer]")).to_have_count(1)
    expect(failure).to_have_count(0)
    assert still_here(page) and address(page) == offers_url(q="spotify")
    expect(page.locator("#supplier-usdt-rate")).to_have_value("300000")


def test_another_page_of_the_list_tried_again_keeps_the_way_back(
    open_panel: OpenPanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry put page 2 in the place of page 1, so the browser's Back left the list."""
    monkeypatch.setattr(supplier_offers_admin, "PAGE_SIZE", 2)
    _offers(5)
    page = open_panel(offers_url(q="chatgpt"))
    lists = re.compile(r"/offers/\?")
    page.route(lists, lambda route: route.abort())
    failure = page.locator("[data-offer-list-failure]")
    retry = failure.get_by_role("link", name="تلاش دوباره")
    page.get_by_role("link", name="صفحه‌ی بعدی").press("Enter")
    # Refused twice, the second link still knows it leads to another page.
    _try_in_vain(retry, failure)
    expect(retry).to_be_focused()
    page.unroute(lists)
    retry.press("Enter")
    here = page.locator('.list-pages [aria-current="page"]')
    expect(here).to_have_text("۲")
    assert address(page) == offers_url(q="chatgpt", page=2)

    page.go_back()
    expect(here).to_have_text("۱")
    assert address(page) == offers_url(q="chatgpt")


def test_a_search_after_the_session_ended_leads_to_the_login_page(open_panel: OpenPanel) -> None:
    _offers(2)
    page = open_panel(offers_url())
    Session.objects.all().delete()
    page.locator("#searchbar").fill("chatgpt")
    page.wait_for_url(f"**{reverse('admin:login')}**")
    assert parse_qs(urlsplit(page.url).query)["next"] == [offers_url(q="chatgpt")]


def test_a_form_sent_after_the_session_ended_links_nothing(open_panel: OpenPanel) -> None:
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    [offer] = _offers()
    here = offers_url(q="chatgpt")
    page = open_panel(here)
    row(page, offer).locator(".offer__connect").click()
    choice = panel_of(page, offer).locator(f'button[value="{plan.pk}"]')
    expect(choice).to_be_visible()
    Session.objects.all().delete()
    choice.click()
    page.wait_for_url(f"**{reverse('admin:login')}**")
    # Signing in leads back to the list, not to the address that only takes a form.
    assert parse_qs(urlsplit(page.url).query)["next"] == [here]
    assert not PlanSupplierLink.objects.exists()


def test_a_second_press_and_a_lost_answer_never_link_twice(open_panel: OpenPanel) -> None:
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    offer, other = _offers(2)
    page = open_panel(offers_url())
    create = reverse("admin:catalog_product_supplier_watch_link_create")
    sent: list[str] = []
    page.on("request", lambda r: sent.append(r.url) if r.method == "POST" else None)

    row(page, offer).locator(".offer__connect").click()
    choice = panel_of(page, offer).locator(f'button[value="{plan.pk}"]')
    # Two presses in one breath: the second finds the row busy.
    choice.evaluate("(button) => { button.click(); button.click(); }")
    expect(row(page, offer).locator(".offer__linked")).to_be_visible()
    assert len(sent) == 1
    assert PlanSupplierLink.objects.count() == 1

    # The connection drops: the panel says so where the operator is, and keeps the choices.
    stay_here(page)
    page.route(f"**{create}", lambda route: route.abort())
    row(page, other).locator(".offer__connect").click()
    choice = panel_of(page, other).locator(f'button[value="{plan.pk}"]')
    choice.click()
    failure = row(page, other).locator("[data-offer-failure]")
    expect(failure).to_have_attribute("role", "alert")
    expect(failure).to_contain_text("مطمئن نیستیم تغییرتان ثبت شده باشد")
    expect(choice).to_be_visible()
    assert still_here(page)
    assert PlanSupplierLink.objects.count() == 1

    # And it works again once the connection is back.
    page.unroute(f"**{create}")
    choice.click()
    expect(row(page, other).locator(".offer__linked")).to_be_visible()
    expect(failure).to_have_count(0)


@pytest.fixture
def without_script(browser: Browser, live_server) -> Iterator[Page]:
    client = Client()
    client.force_login(User.objects.create_superuser("no-script@example.test"))
    context = browser.new_context(java_script_enabled=False, viewport={"width": 390, "height": 844})
    context.set_default_timeout(8_000)
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    page.goto(live_server.url + offers_url())
    yield page
    context.close()


def test_every_step_works_as_an_ordinary_page_without_a_script(without_script: Page) -> None:
    page = without_script
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    _product("Spotify Premium", "spotify-premium")
    offers = _offers(3)
    page.reload()

    # Filtering is a form with a button, and its answer is an address.
    page.locator("#searchbar").fill("chatgpt")
    page.locator("[data-offer-submit]").click()
    page.wait_for_url("**q=chatgpt**")
    page.locator(".offer-more > summary").click()
    page.locator("#supplier-stock").select_option("in_stock")
    page.locator("[data-offer-submit]").click()
    page.wait_for_url("**stock=in_stock**")
    expect(page.locator("article.offer")).to_have_count(3)

    # The row's button opens the offer's own page, where the plan is searched and linked.
    offer = offers[1]
    row(page, offer).locator(".offer__connect").click()
    expect(page.locator("#offer-page-title")).to_have_text(offer.name)
    page.locator('input[name="plan_q"]').fill("spotify")
    page.get_by_role("button", name="جستجو", exact=True).click()
    expect(page.locator("[data-plan-results]")).to_contain_text("Spotify Premium")
    page.locator('input[name="plan_q"]').fill("chatgpt")
    page.get_by_role("button", name="جستجو", exact=True).click()
    page.locator(f'button[name="plan_id"][value="{plan.pk}"]').click()

    card = page.locator(".link-card")
    expect(card).to_have_count(1)
    expect(page.locator("body")).to_contain_text("تأمین‌کننده‌ی اصلی")
    expect(card.locator(".panel-pill")).to_have_text("آماده")

    # Back to the list: the same filters, and the row says what was done.
    page.locator(".supply-back a").click()
    query = parse_qs(urlsplit(page.url).query)
    assert query["q"] == ["chatgpt"] and query["stock"] == ["in_stock"]
    expect(row(page, offer).locator(".offer__linked")).to_contain_text("آماده")

    row(page, offer).locator(".offer__linked").click()
    card.get_by_role("button", name="حذف اتصال").click()
    expect(card).to_have_count(0)
    expect(page.locator("[data-plan-results]")).to_contain_text("ChatGPT Plus")
    assert not PlanSupplierLink.objects.exists()


@pytest.fixture
def hard_offer() -> SupplierItem:
    """Everything that breaks a layout at once: a very long name with one unbroken word, a
    Russian text with emoji, a price nobody can convert, and four plans."""
    [offer] = _offers(name=LONG_NAME)
    offer.description = RUSSIAN
    offer.price_amount = Decimal("123456789.1234")
    offer.price_currency = "XYZ"
    offer.usd_equivalent_price = None
    offer.warranty_summary = "Гарантия 28 дней " + "x" * 80
    offer.product_id = "id-" + "0123456789abcdef" * 6
    offer.min_quantity = 5
    offer.save()
    plans = [
        *_product("ChatGPT Plus", "chatgpt-plus", prices=(3_800_000, 7_000_000)),
        *_product("یک محصول با نامی بسیار طولانی برای آزمایش شکستن خط‌ها در کارت", "long-name"),
        *_product("Claude" * 9, "unbroken-name"),
    ]
    for plan in plans:
        supplier_watch.add_plan_link(plan.pk, offer.pk)
    # And one more product to choose, so the search and its answers are drawn as well.
    _product("ChatGPT Business برای تیم‌های بزرگ", "chatgpt-business", prices=(999_999_999,))
    return offer


@pytest.mark.parametrize("dark", [False, True])
@pytest.mark.parametrize("width", [320, 390, 1440])
def test_the_hardest_offer_fits_every_width_and_passes_axe(
    open_panel: OpenPanel, hard_offer: SupplierItem, width: int, dark: bool
) -> None:
    page = open_panel(offers_url(), width=width)
    # Colours fade for 140 ms after the switch to dark, and a scan would measure them halfway.
    page.emulate_media(reduced_motion="reduce")
    if dark:
        page.evaluate("() => document.documentElement.classList.add('dark')")
    row(page, hard_offer).locator("[data-offer-open]").last.click()
    panel = panel_of(page, hard_offer)
    expect(panel.locator(".link-card")).to_have_count(4)
    panel.locator("[data-offer-swap]").click()
    panel = panel_of(page, hard_offer)
    expect(panel.locator('input[name="plan_q"]')).to_be_focused()
    expect(panel.locator("[data-plan-results]")).to_contain_text("ChatGPT Business")
    for summary in panel.locator(".link-card__compare > summary").all():
        if summary.evaluate("(node) => !node.parentElement.open"):
            summary.click()
    assert page.evaluate(OVERFLOW) <= 1
    # Nothing is cut inside the panel either: no box is wider than the panel that holds it.
    spilled = panel.evaluate("""(panel) => {
        const edge = panel.getBoundingClientRect();
        return [...panel.querySelectorAll('*')]
            .filter((node) => node.checkVisibility() && !node.closest('.sr-only, thead'))
            .filter((node) => {
                const box = node.getBoundingClientRect();
                return box.width > 0 && (box.left < edge.left - 1 || box.right > edge.right + 1);
            })
            .map((node) => node.outerHTML.slice(0, 120));
    }""")
    assert spilled == []
    small = page.locator(".offer-results").evaluate("""(root) =>
        [...root.querySelectorAll('a, button, summary, input')]
            .filter((node) => node.checkVisibility() && !node.closest('ul.offer__facts, h3, p'))
            // A box is pressed through the label around it.
            .map((node) => (node.type === 'checkbox' && node.closest('label')) || node)
            .filter((node) => node.getBoundingClientRect().height < 44)
            .map((node) => node.outerHTML.slice(0, 120))""")
    assert small == [], "controls under 44px"
    faint = page.locator(".offer-results").evaluate("""(root) =>
        [...root.querySelectorAll('*')]
            .filter((node) => node.checkVisibility() && parseFloat(getComputedStyle(node).fontSize) < 12)
            .map((node) => node.outerHTML.slice(0, 120))""")
    assert faint == [], "text under 12px"

    add_axe(page)
    for url in ("", supplier_offers_admin.offer_url(hard_offer.pk)):
        if url:
            page.goto(page.url.split("/admin/")[0] + url)
            if dark:
                page.evaluate("() => document.documentElement.classList.add('dark')")
            assert page.evaluate(OVERFLOW) <= 1, "the offer's own page"
            add_axe(page)
        result = page.evaluate(RUN_AXE)
        assert result["passes"], "axe checked nothing"
        assert [
            (violation["id"], [node["target"] for node in violation["nodes"]][:3])
            for violation in result["violations"]
        ] == [], (url, dark)


@pytest.mark.parametrize("width", [390, 1440])
def test_a_plan_in_hand_stays_in_view_and_never_covers_the_row_it_leads_to(
    open_panel: OpenPanel, width: int
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    [plan] = _product("ChatGPT Plus", "chatgpt-plus")
    offers = _offers(20)
    page = open_panel(f"{offers_url(plan=plan.pk)}#offer-{offers[12].pk}", width=width)
    expect(row(page, offers[12])).to_be_in_viewport()
    # A phone keeps the plan's name and the way to the next one, and lets the rest scroll away.
    held = page.locator("#supply-plan-bar" if width >= 768 else "[data-plan-bar-line]")
    expect(held).to_be_in_viewport(ratio=1)
    expect(held).to_contain_text("ChatGPT Plus")
    bar = held.bounding_box()
    shown = row(page, offers[12]).bounding_box()
    assert bar is not None and shown is not None
    assert shown["y"] >= bar["y"] + bar["height"], "the bar covers the row"
    assert page.evaluate(OVERFLOW) <= 1


def test_the_english_list_reads_left_to_right_and_fits(
    open_panel: OpenPanel, hard_offer: SupplierItem, settings
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    page = open_panel(offers_url(), width=390)
    page.context.add_cookies(
        [{"name": settings.LANGUAGE_COOKIE_NAME, "value": "en", "url": page.url}]
    )
    page.goto(page.url)
    expect(page.locator("html")).to_have_attribute("dir", "ltr")
    row(page, hard_offer).locator("[data-offer-open]").last.click()
    expect(panel_of(page, hard_offer).locator(".link-card")).to_have_count(4)
    assert page.evaluate(OVERFLOW) <= 1
    logo = row(page, hard_offer).locator(".offer__logo").bounding_box()
    name = row(page, hard_offer).locator(".offer__name").bounding_box()
    assert logo is not None and name is not None and logo["x"] < name["x"]
