"""Storefront details a real Chromium shows and a template test cannot: stacking, rows and targets.

Each test builds the state its defect needed and reads the rendered page, the way the visitor
meets it: a focused skip link, a legal page's links and headings, the offers banner, the toast
after the header has moved, a category's last row, the order list's tabs.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from PIL import Image
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.catalog.models import Category, Plan, Product, ProductSection
from apps.cms.models import Page
from apps.core.tests.test_accessibility_browser import STYLED, context_for
from apps.core.tests.test_phone_layout_browser import shop as shop
from apps.core.tests.test_trust_seal import HOST, seal  # noqa: F401
from apps.orders import services
from apps.orders.tests.test_paid_cancellation import paid_order

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [390, 1440])
def test_a_product_demo_can_play_on_a_fresh_load(
    browser, live_server, shop, settings, tmp_path, width
):
    settings.MEDIA_ROOT = tmp_path
    clip = Path(__file__).with_name("fixtures") / "product-demo.mp4"
    (tmp_path / clip.name).write_bytes(clip.read_bytes())
    product = Product.objects.public().first()
    ProductSection.objects.create(product=product, kind="includes", video=clip.name)

    with browser.new_page(viewport={"width": width, "height": 850}, has_touch=width == 390) as page:
        page.route(
            "**/media/product-demo.mp4*",
            lambda route: route.fulfill(path=clip, content_type="video/mp4"),
        )
        page.goto(live_server.url + product.get_absolute_url())
        demo = page.locator("[data-product-demo]")
        video = demo.locator("video")
        play = demo.get_by_role("button", name=re.compile("تماشای ویدیو"))
        expect(play).to_be_visible()
        expect(video).to_have_js_property("controls", False)
        play.scroll_into_view_if_needed()
        expect(play).to_be_in_viewport()
        assert play.bounding_box() == video.bounding_box()
        if width == 390:
            play.tap()
        else:
            play.click()
        expect(play).to_be_hidden()
        expect(video).to_have_js_property("controls", True)
        page.wait_for_function(
            "() => document.querySelector('[data-product-demo] video').currentTime > 0"
        )


@pytest.mark.parametrize("width", [390, 1440])
def test_a_picture_beside_a_feature_opens_large_also_without_a_plan(
    browser, live_server, shop, settings, tmp_path, width
):
    settings.MEDIA_ROOT = tmp_path
    Image.new("RGB", (1600, 900)).save(tmp_path / "screen.png")
    product = Product.objects.public().first()
    Plan.objects.filter(product=product).delete()
    ProductSection.objects.create(
        product=product,
        kind="includes",
        body="### ایجنت‌ها\nمتن.",
        image="screen.png",
        image_alt="محیط Antigravity",
    )

    with browser.new_page(viewport={"width": width, "height": 850}, has_touch=width == 390) as page:
        page.goto(live_server.url + product.get_absolute_url())
        link = page.get_by_role("link", name="محیط Antigravity")
        sheet = page.get_by_role("dialog", name="محیط Antigravity")
        small = link.locator("img").bounding_box()["width"]
        # Without the script the picture itself opens.
        assert link.get_attribute("href").endswith("/media/screen.png")
        if width == 390:
            link.tap()
        else:
            link.click()
        expect(sheet).to_be_visible()
        assert sheet.locator("img").bounding_box()["width"] > 2 * small
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.keyboard.press("Escape")
        expect(sheet).to_be_hidden()
        expect(link).to_be_focused()


def test_a_tall_picture_opens_no_smaller_and_from_its_top(
    browser, live_server, shop, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    product = Product.objects.public().first()
    for number, name in enumerate(("first.png", "second.png")):
        Image.new("RGB", (1080, 2400)).save(tmp_path / name)
        ProductSection.objects.create(
            product=product, kind="includes", image=name, image_alt=name, sort_order=number
        )

    with browser.new_page(viewport={"width": 1366, "height": 768}) as page:
        page.goto(live_server.url + product.get_absolute_url())
        for name in ("first.png", "second.png"):
            link = page.get_by_role("link", name=name)
            link.scroll_into_view_if_needed()
            small = link.locator("img").bounding_box()["width"]
            link.click()
            body = page.locator(".picture-sheet__body")
            assert body.locator("img").bounding_box()["width"] >= small
            assert body.evaluate("el => el.scrollTop") == 0
            assert body.evaluate("el => { el.scrollTop = 9999; return el.scrollTop; }") > 0
            page.keyboard.press("Escape")


@pytest.mark.usefixtures("seal")
def test_the_enamad_seal_opens_enamad_from_a_product_page(browser, live_server, shop):
    """The seal keeps its spare picture under the same name as the pictures that open large."""
    product = Product.objects.public().first()
    context = browser.new_context(viewport={"width": 390, "height": 850})
    try:
        context.route(f"{HOST}/**", lambda route: route.fulfill(body="enamad"))
        page = context.new_page()
        page.goto(live_server.url + product.get_absolute_url())
        with context.expect_page() as opened:
            page.locator(".v-footer__seal a").click()
        assert opened.value.url.startswith(HOST)
        expect(page.locator("#picture-sheet")).to_be_hidden()
    finally:
        context.close()


def test_playing_one_product_demo_pauses_the_other_and_range_seeking_works(
    browser, live_server, shop, settings, tmp_path
):
    from django.test import RequestFactory

    from config.urls import serve_public_media

    settings.MEDIA_ROOT = tmp_path
    clip = Path(__file__).with_name("fixtures") / "product-demo.mp4"
    for name in ("first.mp4", "second.mp4"):
        (tmp_path / name).write_bytes(clip.read_bytes())
    product = Product.objects.public().first()
    ProductSection.objects.create(product=product, kind="benefits", video="first.mp4", sort_order=0)
    ProductSection.objects.create(
        product=product, kind="includes", video="second.mp4", sort_order=1
    )

    rf = RequestFactory()

    def serve_clip(route):
        url_path = route.request.url.split("/media/", 1)[1].split("?", 1)[0]
        extra = {}
        if rng := route.request.headers.get("range"):
            extra["HTTP_RANGE"] = rng
        resp = serve_public_media(rf.get(f"/media/{url_path}", **extra), url_path, tmp_path)
        body = b"".join(resp.streaming_content) if resp.streaming else resp.content
        headers = {k: v for k, v in resp.headers.items()}
        route.fulfill(status=resp.status_code, body=body, headers=headers)

    with browser.new_page(viewport={"width": 1440, "height": 900}) as page:
        page.route("**/media/*.mp4*", serve_clip)
        page.goto(live_server.url + product.get_absolute_url())
        demos = page.locator("[data-product-demo]")
        expect(demos).to_have_count(2)

        first_play = demos.nth(0).get_by_role("button", name=re.compile("تماشای ویدیو"))
        second_play = demos.nth(1).get_by_role("button", name=re.compile("تماشای ویدیو"))

        first_play.scroll_into_view_if_needed()
        first_play.click()
        page.wait_for_function(
            "() => !document.querySelectorAll('[data-product-demo] video')[0].paused"
        )

        # Seeking along the timeline works because serve_public_media answers byte ranges.
        seeked = page.evaluate("""() => new Promise((resolve) => {
              const v = document.querySelectorAll('[data-product-demo] video')[0];
              const target = Math.min(0.4, (v.duration || 1) / 2);
              const finish = () => resolve({
                seekable: v.seekable.length,
                time: v.currentTime,
                target,
              });
              v.addEventListener('seeked', finish, {once: true});
              v.currentTime = target;
            })""")
        assert seeked["seekable"] > 0
        assert abs(seeked["time"] - seeked["target"]) < 0.25, seeked

        # Starting the second demo pauses the first.
        second_play.scroll_into_view_if_needed()
        second_play.click()
        page.wait_for_function("""() => {
              const [a, b] = document.querySelectorAll('[data-product-demo] video');
              return a.paused && !b.paused;
            }""")

        # Resuming the first via native controls pauses the second.
        page.evaluate("() => document.querySelectorAll('[data-product-demo] video')[0].play()")
        page.wait_for_function("""() => {
              const [a, b] = document.querySelectorAll('[data-product-demo] video');
              return !a.paused && b.paused;
            }""")


FEATURES = """() => [...document.querySelectorAll('.rich__block')].map((block) => {
  const at = (el) => el && (({x, y, width}) => ({x, y, width}))(el.getBoundingClientRect());
  return {block: at(block), words: at(block.querySelector('.rich__words')),
          picture: at(block.querySelector('img'))};
})"""


@pytest.mark.parametrize("width", [390, 1000, 1440])
def test_a_feature_with_a_picture_takes_the_row_and_the_rest_stand_two_by_two(
    browser, live_server, shop, width
):
    product = Product.objects.get(slug="chatgpt-plus")
    ProductSection.objects.create(
        product=product,
        kind="benefits",
        body="\n\n".join(f"### ویژگی {n}\nمتن کوتاه این ویژگی." for n in "۱۲۳۴"),
        image="sections/first.png",
        image_alt="تصویر اول",
    )
    context, page = open_page(browser, live_server, width, "/p/chatgpt-plus/")
    try:
        pictured, second, third, last = page.evaluate(FEATURES)
        whole = pictured["block"]["width"]
        if width < 1440:  # At 1000 the buy box leaves the text a phone's width.
            assert pictured["picture"]["y"] < pictured["words"]["y"], "the words come first"
            assert abs(pictured["picture"]["width"] - whole) <= 1
            assert abs(second["block"]["width"] - whole) <= 1
        else:
            assert pictured["picture"]["x"] < pictured["words"]["x"], "not side by side"
            assert second["block"]["y"] == third["block"]["y"] < last["block"]["y"]
            assert whole * 0.95 < second["block"]["width"] + third["block"]["width"] < whole
            assert abs(last["block"]["width"] - whole) <= 1, "an empty slot beside the last one"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        context.close()


def open_page(browser, live_server, width, path, customer=None, height=900):
    context = context_for(browser, live_server, width, customer)
    page = context.new_page()
    page.set_viewport_size({"width": width, "height": height})
    page.goto(live_server.url + path)
    page.evaluate("document.fonts.ready")
    assert page.evaluate(STYLED), f"a stylesheet on {path} did not load"
    return context, page


@pytest.mark.parametrize("width", [390, 1440])
def test_the_focused_skip_link_is_painted_above_the_sticky_header(
    browser, live_server, shop, width
):
    context, page = open_page(browser, live_server, width, "/")
    try:
        page.keyboard.press("Tab")
        skip = page.locator(".skip")
        expect(skip).to_be_focused()
        box = skip.bounding_box()
        assert box and box["y"] >= 0
        on_top = page.evaluate(
            "([x, y]) => document.elementFromPoint(x, y)?.closest('.skip') !== null",
            [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2],
        )
        assert on_top, "the header is drawn over the focused skip link"
    finally:
        context.close()


LEGAL = (
    "## **مهم** [پشتیبانی](https://t.me/premshop_support) و PremShop\n\n"
    "پیش از پرداخت، مدت اشتراک، زمان تحویل و شرایط گارانتی هر محصول را در صفحه‌ی همان محصول ببینید."
    " اگر سؤالی دارید، [از پشتیبانی بپرسید](https://t.me/premshop_support).\n"
)

LEGAL_READ = """() => {
  const body = document.querySelector('.legal-page__body');
  const link = body.querySelector('a:any-link');
  const h2 = body.querySelector('h2');
  const p = body.querySelector('p');
  const at = getComputedStyle(body);
  const tops = [...h2.children].map((k) => k.getBoundingClientRect().top);
  const link_style = getComputedStyle(link);
  return {
    line: parseFloat(link_style.borderBottomWidth),
    plain: link_style.color === getComputedStyle(p).color,
    display: getComputedStyle(h2).display,
    spread: Math.max(...tops) - Math.min(...tops),
    pad: parseFloat(at.paddingTop),
    strip: body.clientWidth - parseFloat(at.paddingLeft) - parseFloat(at.paddingRight)
      - p.getBoundingClientRect().width,
  };
}"""


@pytest.mark.parametrize("width", [390, 1440])
def test_a_legal_page_has_visible_links_one_row_headings_and_no_empty_strip(
    browser, live_server, shop, width
):
    Page.objects.filter(slug=Page.Slug.TERMS).update(body=LEGAL)
    context, page = open_page(browser, live_server, width, "/terms/")
    try:
        read = page.evaluate(LEGAL_READ)
        assert read["line"] > 0 and not read["plain"], "a link with no cue"
        assert read["display"] != "flex", "a heading's words are split into flex columns"
        assert read["spread"] <= 6, f"a heading's pieces sit on different rows: {read}"
        assert read["pad"] >= 18, "the card's text starts cramped under its edge"
        assert read["strip"] <= 4, f"an empty strip beside the text: {read}"
    finally:
        context.close()


TALLER = """() => {
  const link = document.querySelector('.legal-page__body p a:any-link');
  const text = link.closest('p');
  const without = text.cloneNode(true);
  without.querySelector('a').replaceWith(link.textContent);
  text.after(without);
  const wrong = [];
  for (let width = 160; width <= 600; width += 4) {
    for (const p of [text, without]) p.style.inlineSize = width + 'px';
    const [a, b] = [text, without].map((p) => p.getBoundingClientRect().height);
    if (a > b + 1) wrong.push(width);
  }
  return wrong;
}"""


def test_a_link_in_a_sentence_takes_no_more_room_than_its_words(browser, live_server, shop):
    """It was drawn as a box, taller than its own line, which looked broken in a paragraph."""
    Page.objects.filter(slug=Page.Slug.TERMS).update(
        body="برای ساخت ویدیو و **دستیار ابری** سراغ [Grok + Cursor Premium](/p/x/) بروید.\n"
    )
    context, page = open_page(browser, live_server, 1440, "/terms/")
    try:
        link = page.locator(".legal-page__body p a")
        assert link.evaluate("a => getComputedStyle(a).display") == "inline"
        assert page.evaluate(TALLER) == [], "the link makes its paragraph taller at these widths"
    finally:
        context.close()


CONTRAST = """() => {
  const banner = document.querySelector('.v-offers-band .v-offer-banner');
  const line = banner.querySelector('p:not(.v-eyebrow)');
  const channel = (text) => {
    const [r, g, b, alpha = 1] = text.match(/[\\d.]+/g).map(Number);
    return {rgb: [r, g, b], alpha};
  };
  const lum = ([r, g, b]) => [r, g, b].map((v) => {
    v /= 255;
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  }).reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
  const back = channel(getComputedStyle(banner).backgroundColor).rgb;
  // A translucent text colour shows the banner through it: blend before measuring.
  const text = channel(getComputedStyle(line).color);
  const seen = text.rgb.map((v, i) => v * text.alpha + back[i] * (1 - text.alpha));
  const a = lum(seen);
  const b = lum(back);
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}"""


@pytest.mark.parametrize("width", [390, 1440])
def test_the_offers_banner_line_reads_at_aa_contrast(browser, live_server, shop, width):
    context, page = open_page(browser, live_server, width, "/")
    try:
        assert page.evaluate(CONTRAST) >= 4.5
    finally:
        context.close()


def add_to_cart(page):
    page.locator(".buybox__cta").click()
    expect(page.locator("#cart-toast")).to_be_visible()


@pytest.mark.parametrize(
    "slug,letter", [("chatgpt-plus", "C"), ("jetbrains-all-products-pack", "J")]
)
def test_the_toast_names_its_link_and_marks_a_product_that_has_no_picture(
    browser, live_server, shop, slug, letter
):
    context, page = open_page(browser, live_server, 390, f"/p/{slug}/")
    try:
        add_to_cart(page)
        link = page.locator("#cart-toast a")
        expect(link).to_contain_text("مشاهده‌ی سبد")
        assert link.bounding_box()["width"] > 90, "the link collapsed to an arrow"
        assert (
            page.evaluate("getComputedStyle(document.querySelector('#cart-toast a')).fontSize")
            != "0px"
        )
        art = page.locator("#cart-toast .cart-toast__art")
        expect(art).to_be_visible()
        assert art.evaluate("el => getComputedStyle(el, '::before').content") == f'"{letter}"'
        assert page.locator("#cart-toast").bounding_box()["height"] <= 140
    finally:
        context.close()


def test_the_toast_keeps_below_the_header_when_the_header_slides_back(browser, live_server, shop):
    context, page = open_page(browser, live_server, 390, "/p/chatgpt-plus/", height=600)
    try:
        header = page.locator(".v-header")
        page.mouse.wheel(0, 500)
        expect(header).to_have_class(re.compile("v-header--away"))
        page.wait_for_function(
            "() => document.querySelector('.v-header').getBoundingClientRect().bottom <= 0"
        )
        expect(header).to_have_class(re.compile("v-header--compact"))
        page.wait_for_function("() => document.querySelector('.v-header').style.visibility === ''")
        # The header is out of sight, so the toast first sits at the top of the screen.
        page.evaluate("document.querySelector('.buybox__cta').click()")
        expect(page.locator("#cart-toast")).to_be_visible()
        page.mouse.wheel(0, -60)
        expect(header).not_to_have_class(re.compile("v-header--away"))
        page.wait_for_function(
            "() => Math.abs(document.querySelector('.v-header').getBoundingClientRect().top) < 0.5"
        )
        page.wait_for_function(
            "() => !document.querySelector('.v-header').getAnimations().some(a => a.playState === 'running')"
        )
        page.wait_for_function(
            "() => !document.querySelector('#cart-toast').getAnimations().some(a => a.playState === 'running')"
        )
        page.evaluate(
            "new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        bar, toast = header.bounding_box(), page.locator("#cart-toast").bounding_box()
        assert toast["y"] >= bar["y"] + bar["height"] + 8, (toast, bar)
    finally:
        context.close()


@pytest.mark.parametrize(("width", "fits"), [(1024, False), (1440, True)])
def test_the_page_index_shows_every_entry_or_fades_where_more_follow(
    browser, live_server, shop, width, fits
):
    product = Product.objects.get(slug="chatgpt-plus")
    titles = {
        "benefits": "امکانات پلاس",
        "comparison": "چرا پلاس؟",
        "free": "کدام مدل به کارتان می‌آید؟",
        "includes": "کدنویسی با Codex",
    }
    Product.objects.filter(pk=product.pk).update(usage_notes="پلاس روی اکانت تازه فعال است.")
    for order, (kind, title) in enumerate(titles.items()):
        ProductSection.objects.create(
            product=product, kind=kind, title=title, body="یک بند.", sort_order=order
        )
    context, page = open_page(browser, live_server, width, "/p/chatgpt-plus/")
    try:
        row = page.locator(".pdp__index-list")
        assert row.evaluate("list => list.scrollWidth <= list.clientWidth") is fits
        assert row.evaluate("list => getComputedStyle(list).maskImage") != "none"
        # At the row's own end the last entry's words stand clear of the fade.
        row.evaluate("list => list.scrollTo({left: -list.scrollWidth, behavior: 'instant'})")
        gap = row.evaluate(
            "list => list.querySelector('li:last-child span').getBoundingClientRect().left"
            " - list.getBoundingClientRect().left"
        )
        assert gap >= 31
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_the_page_index_stays_under_the_header_and_marks_the_section_it_jumped_to(
    browser, live_server, shop, width
):
    product = Product.objects.get(slug="chatgpt-plus")
    for order, kind in enumerate(("benefits", "comparison", "includes")):
        ProductSection.objects.create(
            product=product, kind=kind, body="یک بند بلند. " * 300, sort_order=order
        )
    context, page = open_page(browser, live_server, width, "/p/chatgpt-plus/")
    try:
        entry = page.locator(".pdp__index a").nth(2)
        entry.click()
        expect(entry).to_have_attribute("aria-current", "true")
        expect(page.locator(".pdp__index [aria-current]")).to_have_count(1)
        page.wait_for_timeout(600)
        header, index = (
            page.locator(".v-header").bounding_box(),
            page.locator(".pdp__index").bounding_box(),
        )
        heading = page.locator(entry.get_attribute("href") + " h2").bounding_box()
        assert index["y"] >= header["y"] + header["height"] - 1, (index, header)
        assert (
            heading["y"] >= index["y"] + index["height"]
        ), "the index covers the heading it jumped to"
        assert page.evaluate(
            "document.documentElement.scrollWidth <= innerWidth"
        ), "the row widens the page"
    finally:
        context.close()


def test_a_category_ends_with_a_full_row_and_its_intro_rule_spans_the_page(browser, live_server):
    category = Category.objects.create(
        name="ابزار", slug="tools", description="ابزارهایی که هر روز به کار می‌آیند."
    )
    for number in range(4):
        product = Product.objects.create(
            category=category,
            name=f"Tool {number}",
            slug=f"tool-{number}",
            delivery_type=Product.DeliveryType.READY_ACCOUNT,
            status=Product.Status.ACTIVE,
        )
        Plan.objects.create(product=product, title="۱ ماهه", cost_price=1, sale_price=100000)
    context, page = open_page(browser, live_server, 1440, "/c/tools/")
    try:
        grid, ask, intro = (
            page.locator(selector).bounding_box()
            for selector in (".grid", ".grid > .v-request", ".v-category-intro")
        )
        assert ask["width"] >= grid["width"] - 2, "the request card sits alone in one column"
        assert intro["width"] >= grid["width"] - 2, "the rule above the intro stops short"
    finally:
        context.close()


def test_an_odd_number_of_phone_facts_leaves_no_empty_slot(browser, live_server, shop):
    context, page = open_page(browser, live_server, 390, "/p/chatgpt-plus/")
    try:
        facts = page.locator(".pdp__facts .fact")
        count = facts.count()
        assert count % 2 == 1, "the fixture no longer gives an odd row to test"
        box = page.locator(".pdp__facts").bounding_box()
        last = facts.nth(count - 1).bounding_box()
        assert last["width"] >= box["width"] - 40, "the last fact leaves a hole beside it"
    finally:
        context.close()


@pytest.mark.parametrize("width", [520, 760])
def test_three_facts_share_one_row_where_the_grid_has_three_columns(
    browser, live_server, shop, width
):
    context, page = open_page(browser, live_server, width, "/p/chatgpt-plus/")
    try:
        facts = page.locator(".pdp__facts .fact")
        assert facts.count() == 3, "the fixture no longer gives three facts to test"
        tops = {round(facts.nth(index).bounding_box()["y"]) for index in range(3)}
        assert len(tops) == 1, "the last fact spans a row of its own and leaves a hole above it"
    finally:
        context.close()


def test_the_phone_category_drawer_keeps_its_scrollbar(browser, live_server, shop):
    context, page = open_page(browser, live_server, 390, "/", height=500)
    try:
        page.locator(".v-mobile-cats summary").first.click()
        expect(page.locator(".v-mobile-cats[open]").first).to_be_visible()
        tabs = page.locator(".v-mobile-cats .v-directory.is-tabbed > *")
        assert tabs.count() >= 1
        for index in range(tabs.count()):
            assert tabs.nth(index).evaluate("el => getComputedStyle(el).scrollbarWidth") != "none"
    finally:
        context.close()


def test_the_order_status_tabs_are_full_height_targets_inside_the_phone(
    browser, live_server, shop, settings
):
    settings.FIELD_ENCRYPTION_KEY = Fernet.generate_key().decode()
    settings.FIELD_ENCRYPTION_KEY_FALLBACKS = []
    customer = User.objects.create_user(
        "customer@example.test", phone="09121230001", is_verified=True
    )
    operator = User.objects.create_superuser("operator@example.test")
    line = services.OrderLine(shop.plans.get(), 1)
    paid_order(customer, operator, [line])
    # One group of orders needs no tabs; an unpaid order makes a second.
    services.place_order(user=customer, lines=[line])
    context, page = open_page(browser, live_server, 390, "/account/orders/", customer)
    try:
        tabs = page.locator(".order-tabs a")
        assert tabs.count() == 3
        boxes = [tabs.nth(i).bounding_box() for i in range(3)]
        assert all(box["height"] >= 44 for box in boxes), boxes
        assert all(box["x"] >= 0 and box["x"] + box["width"] <= 390 for box in boxes), boxes
        assert all(tabs.nth(i).evaluate("e => e.scrollWidth <= e.clientWidth") for i in range(3))
    finally:
        context.close()


def test_the_phone_offers_seal_keeps_its_up_to_word(browser, live_server, shop):
    context, page = open_page(browser, live_server, 390, "/")
    try:
        up_to = page.locator(".v-offer-tag small").first
        expect(up_to).to_have_text("تا")
        expect(up_to).to_be_visible()
        expect(page.locator(".v-offer-tag small").last).to_be_hidden()
    finally:
        context.close()


def test_a_press_on_the_wide_menus_empty_margin_closes_it(browser, live_server, shop):
    context, page = open_page(browser, live_server, 1440, "/")
    try:
        page.locator(".v-all-menu summary").click()
        expect(page.locator(".v-all-menu[open]")).to_be_visible()
        # The panel spans the screen, so a press beside its content lands on the panel itself.
        page.locator(".v-all-menu__panel").dispatch_event("pointerdown")
        expect(page.locator(".v-all-menu[open]")).to_have_count(0)
    finally:
        context.close()


def test_a_press_on_the_wide_menus_scrollbar_keeps_it_open(browser, live_server, shop):
    # Headless Chromium hides scrollbars; a press on one reports the panel as its target.
    drawn = browser.browser_type.launch(ignore_default_args=["--hide-scrollbars"])
    try:
        context, page = open_page(drawn, live_server, 1440, "/", height=300)
        page.locator(".v-all-menu summary").click()
        panel = page.locator(".v-all-menu__panel")
        expect(panel).to_be_visible()
        gutter = panel.evaluate("""el => {
              const box = el.getBoundingClientRect();
              const width = el.offsetWidth - el.clientWidth;
              const x = el.clientLeft > 0 ? box.left + el.clientLeft / 2 : box.right - width / 2;
              return {scrolls: el.scrollHeight > el.clientHeight, width, x, y: box.top + el.clientHeight / 2};
            }""")
        assert gutter["scrolls"] and gutter["width"] > 0, "the fixture has no scrollbar to press"
        page.mouse.move(gutter["x"], gutter["y"])
        page.mouse.down()
        page.mouse.up()
        expect(page.locator(".v-all-menu[open]")).to_be_visible()
    finally:
        drawn.close()
