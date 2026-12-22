"""Working through the offers list without leaving it, with a mouse, a keyboard and no script."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from decimal import Decimal
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.contrib.sessions.models import Session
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
    SupplierSnapshot,
)
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.core.tests.test_accessibility_browser import RUN_AXE, add_axe
from apps.core.tests.test_panel_session import browser_cookies

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

OpenPanel = Callable[..., Page]
OVERFLOW = "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
LONG_NAME = (
    "ChatGPT Plus Team Business workspace invitation, 1 month, full warranty, instant "
    "delivery-" + "unbroken" * 14
)
RUSSIAN = "Гарантия 28 дней \N{WRAPPED PRESENT}\nВыдача сразу после оплаты \N{HIGH VOLTAGE SIGN}\N{VARIATION SELECTOR-16}\n" + "строка описания " * 90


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
    page.locator(f'a[href="{here}#offer-{offer.pk}"]').first.click()
    page.wait_for_url(f"**{here}#offer-{offer.pk}")
    expect(row(page, offer)).to_be_in_viewport()
    expect(row(page, offer).locator(".offer__linked")).to_contain_text("ChatGPT Plus")
    expect(page.locator("#supplier-q")).to_have_value("chatgpt")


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
    supplier_watch.add_plan_link(plan.pk, first.pk)
    page = open_panel(offers_url())
    stay_here(page)
    row(page, second).locator(".offer__connect").click()
    panel_of(page, second).locator(f'button[value="{plan.pk}"]').click()

    card = panel_of(page, second).locator(".link-card")
    expect(card).to_contain_text("تأمین‌کننده‌ی جایگزین پلن")
    # The comparison to confirm is already open beside the button that confirms it.
    expect(card.locator("table")).to_be_visible()
    card.get_by_role("button", name="تأیید هم‌خوانی مشخصات").click()
    expect(panel_of(page, second).locator(".offer-panel__notice")).to_be_visible()
    expect(row(page, second).locator(".offer__linked")).to_contain_text("تأییدشده")
    expect(card.locator("table")).to_be_hidden()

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
    expect(page.locator("#supplier-q")).to_have_value("ChatGPT Plus")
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
    sections = page.locator("#supplier-section option")
    expect(sections).to_have_text(
        [re.compile(r"\(۴\)"), re.compile(r"\(۳\)"), re.compile(r"\(۱\)")]
    )
    page.locator("#supplier-q").fill("claude")
    expect(page.locator("article.offer")).to_have_count(1)
    expect(sections).to_have_text([re.compile(r"\(۱\)"), re.compile(r"\(۱\)")])
    # The rate and the refresh lead back to the list as it is filtered now.
    for field in page.locator("input[data-list-url]").all():
        expect(field).to_have_value(offers_url(q="claude"))

    # A link to a place on the page is not another page of the list.
    stay_here(page)
    page.evaluate("() => { window.location.hash = 'offer-results'; }")
    page.go_back()
    page.wait_for_url("**?q=claude")
    assert still_here(page)


def test_a_session_that_ended_leads_to_the_login_page_and_back(open_panel: OpenPanel) -> None:
    [offer] = _offers()
    login = reverse("admin:login")
    page = open_panel(offers_url(q="chatgpt"))
    Session.objects.all().delete()
    row(page, offer).locator(".offer__connect").click()
    page.wait_for_url(f"**{login}**")
    assert str(offer.pk) in parse_qs(urlsplit(page.url).query)["next"][0]
    expect(page.locator("[data-offer]")).to_have_count(0)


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
    expect(failure).to_contain_text("پاسخ درستی از سرور نرسید")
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
    page.locator("#supplier-q").fill("chatgpt")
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
    card.get_by_role("button", name="تأیید هم‌خوانی مشخصات").click()
    expect(card.locator(".panel-pill")).to_have_text("تأییدشده")

    # Back to the list: the same filters, and the row says what was done.
    page.locator(".supply-back a").click()
    query = parse_qs(urlsplit(page.url).query)
    assert query["q"] == ["chatgpt"] and query["stock"] == ["in_stock"]
    expect(row(page, offer).locator(".offer__linked")).to_contain_text("تأییدشده")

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
    bar = page.locator("#supply-plan-bar").bounding_box()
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
