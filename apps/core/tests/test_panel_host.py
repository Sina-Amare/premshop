"""The panel on an address of its own (PANEL_URL): each side answers on its host alone.

A browser gives every host its own origin and cookies, so what runs on a shop page cannot
read the panel. That holds only while no panel page answers on the shop's host and no shop
page on the panel's, and Django holds both by itself, whatever nginx lets through.
"""

from __future__ import annotations

import re

import pytest
from django.test import Client
from django.urls import reverse
from redis.exceptions import RedisError

from apps.catalog.models import Category, Product
from apps.cms.models import Page
from apps.core.middleware import PANEL_COOKIE, PANEL_CSRF_COOKIE
from apps.core.tests.test_panel_session import form_token
from apps.orders.tests.conftest import buyer as buyer
from apps.orders.tests.conftest import plan as plan

pytestmark = pytest.mark.django_db

SHOP, PANEL = "shop.example.test", "panel.shop.example.test"
TOKEN = re.compile(r'(name="csrfmiddlewaretoken" value=")\w+')


@pytest.fixture(autouse=True)
def two_addresses(settings) -> None:
    settings.SITE_URL, settings.PANEL_URL = f"https://{SHOP}", f"https://{PANEL}"
    settings.ALLOWED_HOSTS = [SHOP, PANEL]


@pytest.fixture
def shop() -> Client:
    return Client(HTTP_HOST=SHOP)


@pytest.fixture
def panel() -> Client:
    return Client(HTTP_HOST=PANEL)


def seen(response) -> tuple:
    """All that a visitor can tell of an answer, but for the token drawn anew for each page."""
    cookies = {name: morsel["path"] for name, morsel in response.cookies.items()}
    body = TOKEN.sub(r"\1", response.content.decode())
    # The sign-in link leads back to the address that was asked for.
    body = body.replace(f"next={response.wsgi_request.path}", "next=here")
    return response.status_code, dict(response.headers) | {"Content-Length": ""}, cookies, body


@pytest.mark.parametrize("visitor", ["anonymous", "customer", "operator"])
@pytest.mark.parametrize("method", ["get", "post"])
def test_on_the_shops_host_a_panel_address_is_a_page_that_does_not_exist(
    shop, buyer, admin_user, visitor, method
):
    if visitor != "anonymous":
        # The panel's session, were one ever sent here, opens nothing either.
        shop.force_login(buyer if visitor == "customer" else admin_user)
    ask = getattr(shop, method)
    unknown = seen(ask("/no-such-page/"))
    assert unknown[0] == 404

    home = reverse("admin:index")
    # Without its last slash too: Django would answer with the address that has one.
    for path in (home, home.rstrip("/"), reverse("admin:login"), f"{home}no/such/page/"):
        assert seen(ask(path)) == unknown, path


@pytest.mark.parametrize("method", ["get", "head", "post"])
def test_on_the_panels_host_a_shop_address_only_leads_to_the_shop(panel, plan, method):
    ask = getattr(panel, method)
    for path in (
        reverse("home"),
        plan.product.get_absolute_url() + "?from=panel",
        reverse("cart-add"),
        reverse("login-code"),
        reverse("order-tracking", args=["a-token"]),
        "/robots.txt",
        "/no-such-page/",
        "/a%00b/",
    ):
        response = ask(path)
        assert response.status_code == 302, path
        assert response["Location"] == f"https://{SHOP}{path}"
        assert not response.content and not response.cookies, path


def test_the_panel_works_on_its_own_host(panel, admin_user):
    home = reverse("admin:index")
    assert panel.get(home)["Location"].startswith(reverse("admin:login"))
    assert panel.get(home.rstrip("/"))["Location"] == home
    panel.force_login(admin_user)
    assert panel.get(home).status_code == 200
    # An address that the panel lacks keeps the panel's own page, one that no route of the
    # panel matches (a line break in it) included.
    for lacking in (f"{home}no/such/page/", f"{home}a%0Ab"):
        missing = panel.get(lacking)
        assert missing.status_code == 404
        assert "admin/error.html" in {template.name for template in missing.templates}


def test_both_hosts_say_whether_the_site_is_healthy(shop, panel):
    for client in (shop, panel):
        assert client.get(reverse("healthz")).json()["status"] == "ok"


def test_a_host_that_is_neither_gets_no_page():
    stranger = Client(HTTP_HOST="elsewhere.example.test", raise_request_exception=False)
    for path in (reverse("home"), reverse("admin:login")):
        assert stranger.get(path).status_code == 400


def test_a_port_or_a_capital_letter_does_not_change_the_side(shop, panel):
    home, login = reverse("home"), reverse("admin:login")
    assert shop.get(login, HTTP_HOST=f"{SHOP.upper()}:8443").status_code == 404
    assert panel.get(login, HTTP_HOST=f"{PANEL.upper()}:8443").status_code == 200
    assert panel.get(home, HTTP_HOST=f"{PANEL.upper()}.:8443").status_code == 302


def test_with_one_address_both_sides_answer_on_any_host(client, settings):
    settings.PANEL_URL, settings.ALLOWED_HOSTS = "", ["*"]
    for host in (SHOP, "192.0.2.7:8000"):
        assert client.get(reverse("home"), HTTP_HOST=host).status_code == 200
        assert client.get(reverse("admin:login"), HTTP_HOST=host).status_code == 200


def test_the_panel_takes_no_form_from_a_page_of_the_shop(admin_user):
    """The two hosts are one site to a browser's SameSite rule, and either can set a cookie
    that the other receives, so the form's origin is what tells them apart."""
    panel = Client(HTTP_HOST=PANEL, enforce_csrf_checks=True)
    panel.force_login(admin_user)
    url = reverse("admin:catalog_category_add")
    from apps.catalog.tests.test_admin import form_of

    typed = form_of(panel, url, "category_form") | {"name": "آموزش", "slug": "learn"}

    for origin in (f"http://{SHOP}", f"http://{SHOP}:80", "null"):
        assert panel.post(url, typed, HTTP_ORIGIN=origin).status_code == 403, origin
        assert not Category.objects.filter(slug="learn").exists()
    assert panel.post(url, typed, HTTP_ORIGIN=f"http://{PANEL}").status_code == 302
    assert Category.objects.filter(slug="learn").exists()


def test_the_shop_takes_no_form_from_the_panels_host(plan):
    shop = Client(HTTP_HOST=SHOP, enforce_csrf_checks=True)
    typed = {"phone": "09121110002"} | form_token(shop.get(reverse("login-code")))
    refused = shop.post(reverse("login-code"), typed, HTTP_ORIGIN=f"http://{PANEL}")
    assert refused.status_code == 403
    sent = shop.post(reverse("login-code"), typed, HTTP_ORIGIN=f"http://{SHOP}")
    assert sent.status_code == 302


def test_a_cookie_of_one_host_is_never_sent_to_the_other(shop, panel, admin_user):
    """A cookie that names a domain goes to every host under it."""
    asked = (shop.get(reverse("login-code")), panel.get(reverse("admin:login")))
    cookies = {name: morsel for page in asked for name, morsel in page.cookies.items()}
    assert PANEL_CSRF_COOKIE in cookies
    panel.force_login(admin_user)
    changed = panel.get(reverse("admin:index"))
    cookies |= dict(changed.cookies)
    assert len(cookies) >= 2
    assert not any(morsel["domain"] for morsel in cookies.values())
    assert PANEL_COOKIE not in shop.cookies


@pytest.mark.parametrize("address", ["product", "page"])
def test_a_drafts_preview_runs_outside_the_panels_origin(panel, admin_user, plan, address):
    """The one place where the panel's host draws the shop's own page and runs its scripts."""
    Product.objects.filter(pk=plan.product_id).update(status=Product.Status.DRAFT)
    text, _ = Page.objects.get_or_create(slug="terms", defaults={"title": "Terms"})
    url = {
        "product": reverse("admin:catalog_product_saved", args=[plan.product_id]),
        "page": reverse("admin:cms_page_saved", args=[text.pk]),
    }[address]
    panel.force_login(admin_user)

    response = panel.get(url)

    assert response.status_code == 200
    policy = [rule.strip() for rule in response["Content-Security-Policy"].split(";")]
    [sandbox] = [rule for rule in policy if rule.startswith("sandbox")]
    assert "allow-scripts" in sandbox and "allow-same-origin" not in sandbox
    assert "script-src 'self'" in policy
    # The HTML standard refuses a sandboxed page that also asks for a window group of its own.
    assert response["Cross-Origin-Opener-Policy"] == "unsafe-none"


def test_the_panels_errors_are_its_own_pages(panel, admin_user, monkeypatch, settings):
    """The shop's error pages run the shop's scripts."""
    panel.force_login(admin_user)
    orders = reverse("admin:orders_order_changelist")
    settings.DATA_UPLOAD_MAX_NUMBER_FIELDS = 2
    answers = {
        "a lookup that no list allows": panel.get(orders, {"user__password__startswith": "a"}),
        "a form with too many fields": panel.post(orders, {"a": 1, "b": 2, "c": 3}),
    }

    def redis_is_down(*args, **kwargs):
        raise RedisError

    monkeypatch.setattr("apps.orders.admin.OrderAdmin.get_queryset", redis_is_down)
    answers["no Redis"] = panel.get(orders)

    assert [answer.status_code for answer in answers.values()] == [400, 400, 503]
    for name, answer in answers.items():
        body = answer.content.decode()
        assert "js/storefront.js" not in body, name
        assert f'href="{reverse("admin:index")}"' in body, name
