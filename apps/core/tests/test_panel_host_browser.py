"""The panel walked in a real browser with a host of its own beside the shop's.

Chromium sends every name under localhost to this machine, so the two are two origins with
two cookie jars, as on the server.
"""

from types import SimpleNamespace

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from apps.catalog.models import Product
from apps.catalog.tests.test_admin_browser import product as product
from apps.core.middleware import PANEL_COOKIE
from apps.core.tests.test_content_security_policy_browser import device_fonts
from apps.core.tests.test_panel_session_browser import panel_sign_in

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.fixture
def two_hosts(live_server, settings):
    """Both addresses of the site, (shop, panel)."""
    port = live_server.url.rsplit(":", 1)[1]
    settings.SITE_URL = f"http://localhost:{port}"
    settings.PANEL_URL = f"http://panel.localhost:{port}"
    settings.ALLOWED_HOSTS = ["localhost", "panel.localhost"]
    return settings.SITE_URL, settings.PANEL_URL


@pytest.fixture
def signed_in(browser, two_hosts):
    context = browser.new_context()
    page = context.new_page()
    panel_sign_in(page, SimpleNamespace(url=two_hosts[1]))
    yield page
    context.close()


def test_the_panel_is_walked_on_its_own_host(signed_in, two_hosts, product):
    page, (shop, panel) = signed_in, two_hosts
    Product.objects.filter(pk=product.pk).update(status=Product.Status.ACTIVE)
    [cookie] = [one for one in page.context.cookies() if one["name"] == PANEL_COOKIE]
    assert cookie["domain"] == "panel.localhost"

    # The product's form, its preview beside it, and its page on the shop.
    page.goto(panel + reverse("admin:catalog_product_change", args=[product.pk]))
    page.locator("[data-snapshot-open]").click()
    frame = page.frame_locator(".snapshot-panel iframe")
    expect(frame.locator("h1")).to_contain_text(product.name)
    page.locator("[data-snapshot-close]").click()
    address = product.get_absolute_url()
    with page.context.expect_page() as opened:
        page.locator(f'a[href="{address}"][target=_blank]').first.click()
    expect(opened.value).to_have_url(shop + address)
    expect(opened.value.locator("h1").first).to_contain_text(product.name)

    # The language changes and leads back to the same list with its filters.
    products = f"{panel}{reverse('admin:catalog_product_changelist')}?q=x"
    page.goto(products)
    with page.expect_navigation():
        page.locator("form:has(input[name=language][value=en])").last.evaluate(
            "form => form.requestSubmit()"
        )
    expect(page).to_have_url(products)
    expect(page.locator("html")).to_have_attribute("lang", "en")

    # Signing out ends at the panel's own sign-in.
    with page.expect_navigation():
        page.locator(f'form[action="{reverse("admin:logout")}"]').last.evaluate(
            "f => f.requestSubmit()"
        )
    expect(page).to_have_url(panel + reverse("admin:login"))
    page.goto(panel + "/")
    expect(page).to_have_url(shop + "/")


def test_a_script_on_the_shop_cannot_read_the_panel(signed_in, two_hosts):
    page, (shop, panel) = signed_in, two_hosts
    index = reverse("admin:index")
    # The shop's policy stops the request, so the browser's own wall is asked without it.
    blank = page.context.new_page()
    blank.route(shop + "/blank/", lambda route: route.fulfill(content_type="text/html", body=""))
    blank.goto(shop + "/blank/")
    ask = "url => fetch(url, {credentials: 'include'}).then(r => r.text(), e => e.name)"
    assert blank.evaluate(ask, panel + index) == "TypeError"
    # On the shop's own host the panel is a page that does not exist, signed in or not.
    assert blank.evaluate("url => fetch(url).then(r => r.status)", index) == 404


def test_a_drafts_preview_is_whole_and_cannot_read_the_panel(signed_in, two_hosts, product):
    page, (shop, panel) = signed_in, two_hosts
    problems = []
    page.on("pageerror", lambda error: problems.append(str(error)))

    preview = reverse("admin:catalog_product_saved", args=[product.pk])
    assert page.goto(panel + preview).status == 200

    expect(page.locator("h1").first).to_contain_text(product.name)
    assert page.evaluate("self.origin") == "null"
    reach = "url => fetch(url, {credentials: 'include'}).then(r => r.text(), e => e.name)"
    assert page.evaluate(reach, panel + reverse("admin:index")) == "TypeError"
    fonts = page.evaluate(
        "async device => { await document.fonts.ready; return [...document.fonts]"
        ".filter(f => f.status !== 'unloaded' && !device.includes(f.family))"
        ".map(f => `${f.family} ${f.weight} ${f.status}`) }",
        device_fonts(),
    )
    assert fonts and all(font.endswith(" loaded") for font in fonts), fonts
    # The shop's scripts run in it: storefront.js writes this on load.
    expect(page.locator("html")).to_have_attribute("data-motion", "on")
    # Its links lead on to the shop, in a page that is the shop's own again.
    with page.context.expect_page() as opened:
        page.locator('a[href="/"]').first.evaluate("a => { a.target = '_blank'; a.click() }")
    expect(opened.value).to_have_url(shop + "/")
    assert opened.value.evaluate("self.origin") == shop
    assert problems == []
