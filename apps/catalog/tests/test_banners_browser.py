import pytest
from django.urls import reverse
from playwright.sync_api import expect

from apps.catalog.models import Banner
from apps.catalog.tests.test_banners import media as media
from apps.catalog.tests.test_banners import payload

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("width", [390, 1440])
def test_banner_panel_on_phone_and_desktop(
    browser, live_server, admin_client, settings, media, width, tmp_path
):
    list_path = reverse("admin:catalog_banner_changelist")
    add_path = reverse("admin:catalog_banner_add")
    context = browser.new_context(viewport={"width": width, "height": 1000})
    context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": admin_client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )
    page = context.new_page()
    try:
        page.goto(live_server.url + list_path)
        expect(page).to_have_url(live_server.url + list_path)
        expect(page.locator("h1").filter(has_text="بنرها")).to_be_visible()
        page.screenshot(path=str(tmp_path / f"banners-empty-{width}.png"), full_page=True)

        page.goto(live_server.url + add_path)
        expect(page).to_have_url(live_server.url + add_path)
        expect(page.get_by_text("تصویر بدون نوشته باشد.", exact=False)).to_be_visible()
        expect(page.locator("#id_target")).to_have_attribute("dir", "ltr")
        page.locator("#id_target").fill("//example.com")
        page.locator("#banner_form").evaluate(
            "(form) => { form.noValidate = true; form.requestSubmit(); }"
        )
        expect(page.get_by_text("آدرس باید با / شروع شود", exact=False)).to_be_visible()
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
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(tmp_path / f"banner-edit-{width}.png"), full_page=True)
    finally:
        context.close()
