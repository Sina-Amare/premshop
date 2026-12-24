import re
from datetime import timedelta
from io import BytesIO

import pytest
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from playwright.sync_api import expect

from apps.catalog.models import Banner
from apps.catalog.tests.test_banners import media as media
from apps.catalog.tests.test_banners import payload, upload
from apps.core.tests.test_content_security_policy_browser import add_style
from apps.core.tests.test_panel_session import browser_cookies

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("width", [390, 1440])
def test_banner_panel_on_phone_and_desktop(
    browser, live_server, admin_client, settings, media, width, tmp_path
):
    list_path = reverse("admin:catalog_banner_changelist")
    add_path = reverse("admin:catalog_banner_add")
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(browser_cookies(admin_client, live_server.url))
    page = context.new_page()
    try:
        page.goto(live_server.url + list_path)
        expect(page).to_have_url(live_server.url + list_path)
        expect(page.locator("h1").filter(has_text="بنرها")).to_be_visible()
        page.screenshot(path=str(tmp_path / f"banners-empty-{width}.png"), full_page=True)

        page.goto(live_server.url + add_path)
        expect(page).to_have_url(live_server.url + add_path)
        expect(page.get_by_text("پیام بنر را در کادر متن بنویسید، نه روی تصویر.")).to_be_visible()
        expect(page.get_by_text("اگر بنر دکمه نمی‌خواهد، خالی بگذارید.")).to_be_visible()
        expect(
            page.get_by_text(
                "کلمه‌هایی که می‌خواهید رنگی باشد، دقیقاً همان‌طور که در متن بنر نوشته‌اید."
            )
        ).to_be_visible()
        expect(page.locator("#id_target")).to_have_attribute("dir", "ltr")
        page.locator("#id_target").fill("//example.com")
        page.locator("#banner_form").evaluate(
            "(form) => { form.noValidate = true; form.requestSubmit(); }"
        )
        # Under its field, and in the list at the top that leads there.
        for place in (".field-target .errorlist", '.form-refusals a[href="#id_target"]'):
            expect(page.locator(place)).to_be_visible()
            expect(page.locator(place)).to_contain_text("لینک باید با")
        page.screenshot(path=str(tmp_path / f"banner-invalid-{width}.png"), full_page=True)

        label = "دیدن اشتراک‌های هوش مصنوعی و ابزارهای برنامه‌نویسی"
        assert admin_client.post(add_path, payload(label=label)).status_code == 302
        banner = Banner.objects.get()
        artwork = {
            live_server.url + image.url: image.path
            for image in (banner.phone_image, banner.desktop_image)
        }
        for url in artwork:
            page.route(
                url,
                lambda route: route.fulfill(
                    path=artwork[route.request.url], content_type="image/webp"
                ),
            )
        change_path = reverse("admin:catalog_banner_change", args=[banner.pk])
        page.goto(live_server.url + change_path)
        expect(page).to_have_url(live_server.url + change_path)
        expect(page.locator("#id_label")).to_have_value(label)
        for name in ("تصویر گوشی", "تصویر دسکتاپ"):
            image = page.get_by_role("img", name=name, exact=True)
            expect(image).to_be_visible()
            expect(image).to_have_js_property("complete", True)
            assert image.evaluate("(image) => image.naturalWidth > 0")
            assert image.bounding_box()["width"] >= 190
        for field in ("phone_image", "desktop_image"):
            # A stored path such as /media/banners/x.webp must not flip its slash in RTL.
            box = page.locator(f".field-{field} input[type=text]")
            expect(box).to_have_css("direction", "ltr")
            expect(box).to_have_css("unicode-bidi", "isolate")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(tmp_path / f"banner-edit-{width}.png"), full_page=True)
    finally:
        context.close()


@pytest.mark.parametrize("width, phone", [(390, True), (1440, False)])
def test_home_banner_loads_one_image_without_moving_content(
    browser, live_server, admin_client, media, width, phone
):
    label = "برای خبرهای تازه‌ی فروشگاه و تخفیف‌های این هفته، کانال تلگرام را دنبال کنید"
    highlight = "تخفیف‌های این هفته"
    action = "دیدن کانال"
    target = "https://t.me/premshop_announcements"
    now = timezone.localtime()
    start, end = now - timedelta(days=1), now + timedelta(days=1)
    response = admin_client.post(
        reverse("admin:catalog_banner_add"),
        payload(
            label=label,
            label_highlight=highlight,
            action_label=action,
            target=target,
            starts_at_0=start.date().isoformat(),
            starts_at_1="12:00:00",
            ends_at_0=end.date().isoformat(),
            ends_at_1="12:00:00",
        ),
    )
    assert response.status_code == 302, response.context["adminform"].form.errors
    campaign = Banner.objects.get()
    selected = campaign.phone_image if phone else campaign.desktop_image
    requests = []
    held = []
    context = browser.new_context(viewport={"width": width, "height": 900})
    try:
        page = context.new_page()
        page.route("**/media/banners/*.webp", lambda route: held.append(route))
        page.on("request", lambda request: requests.append(request.url))
        with page.expect_request(live_server.url + selected.url, timeout=8000):
            page.goto(live_server.url + reverse("home"), wait_until="domcontentloaded")
            banner = page.locator("#home-banner")
            banner.scroll_into_view_if_needed()
        expect(banner).to_be_visible()
        expect(page.locator("a#home-banner, #home-banner a")).to_have_count(1)
        expect(banner).to_have_accessible_name(f"{label} {action}")
        expect(banner).to_have_attribute("href", target)
        expect(banner.get_by_text(label, exact=True)).to_have_count(1)
        expect(banner.get_by_text(action, exact=True)).to_have_count(1)
        expect(banner.locator(".v-home-banner__action use")).to_have_attribute(
            "href", "#i-telegram"
        )
        page.evaluate("document.fonts.ready")
        # The art stands on the right, so the copy keeps to the left side, and
        # the chosen words and the button read at a size a phone can use.
        assert banner.evaluate("""el => {
            const outer = el.getBoundingClientRect();
            const copy = el.querySelector('.v-home-banner__copy').getBoundingClientRect();
            const mark = getComputedStyle(el.querySelector('.v-home-banner__mark'));
            const title = getComputedStyle(el.querySelector('.v-home-banner__title'));
            const button = getComputedStyle(el.querySelector('.v-home-banner__action'));
            return copy.right <= outer.left + outer.width * 0.56 &&
                mark.color !== title.color && parseFloat(button.fontSize) >= 14;
        }""")
        expect(banner.locator("img")).to_have_js_property("complete", False)
        before = banner.evaluate(
            "el => [el.offsetHeight, document.querySelector('#products').offsetTop]"
        )
        ratio = 2 if phone else 4
        assert before[0] >= banner.bounding_box()["width"] / ratio - 1
        assert len(held) == 1
        held[0].fulfill(path=selected.path, content_type="image/webp")
        expect(banner.locator("img")).to_have_js_property("complete", True)
        expect(banner.locator("img")).to_have_js_property(
            "currentSrc", live_server.url + selected.url
        )
        assert (
            banner.evaluate(
                "el => [el.offsetHeight, document.querySelector('#products').offsetTop]"
            )
            == before
        )
        assert [url for url in requests if "/media/banners/" in url] == [
            live_server.url + selected.url
        ]

        banner.focus()
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Tab")
        expect(banner).to_be_focused()
        assert banner.evaluate(
            "el => el.matches(':focus-visible') && getComputedStyle(el).outlineStyle !== 'none'"
        )
        if phone:
            page.set_viewport_size({"width": 320, "height": 900})
            add_style(page, "html {font-size: 200%;}")
            assert banner.evaluate("""el => {
                const outer = el.getBoundingClientRect();
                const copy = el.querySelector('.v-home-banner__copy');
                const inner = copy.getBoundingClientRect();
                return outer.height > outer.width / 2 &&
                    inner.right <= outer.right && inner.left >= outer.left &&
                    inner.bottom <= outer.bottom && copy.scrollWidth <= copy.clientWidth + 1 &&
                    document.documentElement.scrollWidth <= innerWidth;
            }""")
            art = banner.locator("img").bounding_box()
            assert art["width"] / (2 * art["height"]) >= 0.89
        page.route(target, lambda route: route.fulfill(body="Telegram"))
        page.keyboard.press("Enter")
        expect(page).to_have_url(target)
    finally:
        context.close()


def luminance(rgb):
    def linear(channel):
        channel /= 255
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(channel) for channel in rgb)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


@pytest.mark.parametrize("width, large_text", [(390, False), (390, True), (1440, False)])
def test_home_banner_copy_stays_readable_on_light_art(
    browser, live_server, admin_client, media, width, large_text
):
    now = timezone.localtime()
    start, end = now - timedelta(days=1), now + timedelta(days=1)
    response = admin_client.post(
        reverse("admin:catalog_banner_add"),
        payload(
            label="برای اطلاع از آخرین تخفیف‌ها و محصولات ویژه، کانال تلگرام ما را دنبال کنید",
            label_highlight="آخرین تخفیف‌ها",
            action_label="عضویت در کانال",
            # White is the brightest art a valid upload can bring.
            phone_image=upload(colour="white"),
            desktop_image=upload((1600, 400), colour="white"),
            starts_at_0=start.date().isoformat(),
            starts_at_1="12:00:00",
            ends_at_0=end.date().isoformat(),
            ends_at_1="12:00:00",
        ),
    )
    assert response.status_code == 302, response.context["adminform"].form.errors
    campaign = Banner.objects.get()
    art = {
        live_server.url + image.url: image.path
        for image in (campaign.phone_image, campaign.desktop_image)
    }
    context = browser.new_context(viewport={"width": width, "height": 900})
    try:
        page = context.new_page()
        page.route(
            "**/media/banners/*.webp",
            lambda route: route.fulfill(path=art[route.request.url], content_type="image/webp"),
        )
        page.goto(live_server.url + reverse("home"))
        if large_text:
            add_style(page, "html {font-size: 200%;}")
        banner = page.locator("#home-banner")
        banner.scroll_into_view_if_needed()
        expect(banner.locator("img")).to_have_js_property("complete", True)
        page.evaluate("document.fonts.ready")
        colours = banner.evaluate(
            "el => ['.v-home-banner__title', '.v-home-banner__mark']"
            ".map(selector => getComputedStyle(el.querySelector(selector)).color)"
        )
        # Hide the words but keep their boxes, then read what is left behind them.
        add_style(
            page,
            ".v-home-banner__title, .v-home-banner__mark"
            " {color: transparent !important; background: none !important}",
        )
        behind = Image.open(BytesIO(banner.locator(".v-home-banner__title").screenshot()))
        brightest = luminance(high for _low, high in behind.convert("RGB").getextrema())
        for colour in colours:
            text = luminance(int(value) for value in re.findall(r"\d+", colour)[:3])
            assert (text + 0.05) / (brightest + 0.05) >= 4.5, (colour, brightest)
    finally:
        context.close()
