import pytest
from playwright.sync_api import expect

from apps.catalog.management.commands.seed_catalog import CATEGORIES
from apps.catalog.models import Category, Product

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.fixture
def categories():
    for order, (slug, name, icon, tone, art) in enumerate(CATEGORIES):
        category = Category.objects.create(
            slug=slug, name=name, icon=icon, tone=tone, art=art, sort_order=order
        )
        Product.objects.create(
            slug=f"product-{slug}", name=f"Service {order}", status="active", category=category
        )


@pytest.mark.parametrize("width", [320, 390, 1001, 1150, 1151, 1440])
def test_category_themes_fit_the_existing_storefront(browser, live_server, categories, width):
    music = Category.objects.get(slug="music")
    video = Product.objects.get(slug="product-media")
    video.additional_categories.add(music)
    video.brand_colour = "#057a4f"
    video.save(update_fields=["brand_colour"])
    with browser.new_page(
        viewport={"width": width, "height": 900}, reduced_motion="reduce"
    ) as page:
        page.goto(live_server.url)
        expect(page.locator(".v-hero__chip[data-dept]")).to_have_count(7)
        expect(page.locator(".v-dept-banner[data-dept-tone]")).to_have_count(7)
        band_links = page.locator("#products .v-dept-more")
        expect(band_links).to_have_text(["دیدن این دسته"] * 7)
        # Readable where it shows its words; on a phone it is an arrow named for screen readers.
        assert band_links.evaluate_all(
            "links => links.every(link => { const size = parseFloat(getComputedStyle(link).fontSize);"
            " return size >= 12 || (size === 0 && link.getAttribute('aria-label')); })"
        )
        assert page.evaluate("document.documentElement.scrollWidth") == width
        nav = page.locator(".v-desktop-cats") if width > 1150 else page.locator(".v-mobile-cats")
        if width <= 1150:
            nav.locator("summary").press("Enter")
            dropdown = nav.locator("nav").bounding_box()
            assert 0 <= dropdown["x"] <= dropdown["x"] + dropdown["width"] <= width
        if width > 1150:
            # «همه‌ی سرویس‌ها» opens every department with its products, by logo and name.
            menu = page.locator(".v-all-menu")
            expect(menu.locator("summary")).to_have_text("همه‌ی سرویس‌ها")
            menu.locator("summary").press("Enter")
            panel = menu.locator(".v-all-menu__panel").bounding_box()
            assert 0 <= panel["x"] <= panel["x"] + panel["width"] <= width
            expect(menu.locator(".v-directory__dept")).to_have_count(7)
            expect(menu.locator('.v-directory__list a[href="/p/product-media/"]')).to_have_count(2)
            menu.locator("summary").press("Escape")
            expect(menu).not_to_have_attribute("open", "")
            links = nav.locator(":scope > a[data-dept]")
        else:
            links = nav.locator(".v-directory__dept")
            expect(nav.locator('.v-directory__list a[href="/p/product-media/"]')).to_have_count(2)
        expect(links).to_have_count(7)
        expected_links = [f"/c/{slug}/" for slug, *_ in CATEGORIES]
        assert links.evaluate_all("nodes => nodes.map(node => node.getAttribute('href'))") == (
            expected_links
        )
        if width > 1150:
            for link in links.all():
                expect(link).to_be_visible()
        else:
            # Departments are tabs: each opens its own section and the link to its page.
            tabs = nav.locator("[role=tab]")
            expect(tabs).to_have_count(7)
            for tab, link in zip(tabs.all(), links.all(), strict=True):
                tab.click()
                expect(tab).to_have_attribute("aria-selected", "true")
                expect(link).to_be_visible()

        for slug, name, *_ in CATEGORIES:
            page.goto(f"{live_server.url}/c/{slug}/")
            expect(page.locator("main h1")).to_have_text(name)
            expect(page.locator(f'main .pcard a[href="/p/product-{slug}/"]').first).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth") == width

        page.goto(f"{live_server.url}/c/music/")
        expect(page.locator("h1")).to_have_text(music.name)
        expect(page.locator('.dept-art[data-dept-art="headphones"]')).to_have_count(1)
        assert (
            page.locator(".v-dept-hero").evaluate(
                "node => getComputedStyle(node).getPropertyValue('--dept').trim()"
            )
            == "#4d3271"
        )
        assert (
            page.locator(".dept-art__bar").first.evaluate(
                "node => getComputedStyle(node).animationName"
            )
            == "none"
        )
        assert page.evaluate("document.documentElement.scrollWidth") == width
        page.locator(f'main a[href="{video.get_absolute_url()}"]').first.click()
        expect(page.locator("h1")).to_have_text(video.name)
        expect(page.locator(".crumbs a").last).to_have_attribute("href", "/c/media/")
        assert (
            page.locator(".pdp__head").evaluate(
                "node => getComputedStyle(node).getPropertyValue('--dept').trim()"
            )
            == "#851d3d"
        )
        expect(page.locator(".pdp__head .tile--mono")).to_have_css("color", "rgb(5, 122, 79)")
        assert "rgb(5, 122, 79)" in page.locator(".pdp__buy .buybox").evaluate(
            "node => getComputedStyle(node).boxShadow"
        )
        assert page.evaluate("document.documentElement.scrollWidth") == width


@pytest.mark.parametrize("width", [390, 1440])
def test_a_long_edited_category_name_fits_the_header(browser, live_server, categories, width):
    Category.objects.filter(slug="media").update(
        name=(
            "فیلم و سریال و برنامه‌های تلویزیونی برای تماشا در خانه، در سفر، کنار خانواده و همراه دوستان"
        )
    )
    Category.objects.filter(slug="content-creation").update(
        name="تدوین ویدئو، طراحی عکس، موشن و تولید محتوای آموزشی برای شبکه‌های اجتماعی"
    )
    with browser.new_page(viewport={"width": width, "height": 900}) as page:
        page.goto(f"{live_server.url}/c/music/")
        page.evaluate("document.fonts.ready")
        nav = page.locator(".v-desktop-cats") if width == 1440 else page.locator(".v-mobile-cats")
        if width == 390:
            nav.locator("summary").press("Enter")
        if width == 1440:
            row = page.locator(".v-navline__inner").bounding_box()
            faq = page.locator(".v-help").bounding_box()
            assert faq["x"] >= row["x"]
            assert nav.bounding_box()["x"] >= faq["x"] + faq["width"]
        # Only what shows: a closed menu lays its links out in no width at all.
        fits = """(links, width) => {
            const shown = links.filter(link => link.checkVisibility());
            return shown.length > 0 && shown.every(link => {
                const box = link.getBoundingClientRect();
                return box.left >= 0 && box.right <= width && link.scrollWidth <= link.clientWidth;
            });
        }"""
        assert nav.locator(":scope > a[data-dept], .v-directory__dept").evaluate_all(fits, width)
        # The long names fit in the menu too, each department's link once its tab is chosen.
        if width == 1440:
            nav.locator(".v-all-menu summary").press("Enter")
        for slug in ("media", "content-creation"):
            nav.locator(f'[role=tab][aria-controls$="-{slug}"]').click()
            assert nav.locator(f'.v-directory__dept[href="/c/{slug}/"]').evaluate_all(fits, width)
        assert page.evaluate("document.documentElement.scrollWidth") == width


def test_the_phone_category_button_shows_keyboard_focus_with_its_fill(
    browser, live_server, categories
):
    with browser.new_page(viewport={"width": 390, "height": 900}) as page:
        page.goto(live_server.url)
        menu = page.locator(".v-mobile-cats")
        button = menu.locator("summary")
        accent = page.locator(".v-search button").evaluate(
            "node => getComputedStyle(node).backgroundColor"
        )
        button.press("Enter")
        expect(menu).to_have_attribute("open", "")
        expect(button).to_be_focused()
        expect(button).to_have_css("background-color", accent)
        expect(button).to_have_css("color", "rgb(255, 255, 255)")
        expect(button).to_have_css("outline-color", "rgba(0, 0, 0, 0)")
