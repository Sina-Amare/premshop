import pytest
from django.test import RequestFactory
from django.urls import reverse

from apps.core.panel_links import panel_url, read_return_to, safe_panel_path, with_return_to

OFFERS = "/admin/catalog/product/suppliers/offers/"


def test_a_message_links_to_the_panel_at_its_own_address(settings):
    settings.SITE_URL, settings.PANEL_URL = "https://shop.test", "https://panel.shop.test"
    assert panel_url("admin:orders_order_change", 7) == (
        "https://panel.shop.test/admin/orders/order/7/change/"
    )
    settings.PANEL_URL = ""
    assert panel_url("admin:login") == "https://shop.test/admin/login/"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        None,
        "https://evil.example/admin/",
        "//evil.example/admin/",
        "/\\evil.example/admin/",
        "\\\\evil.example",
        "javascript:alert(1)",
        "/account/",
        "/administrator/",
        "/admin/../account/",
        "/admin/%2e%2e/account/",
        # A browser reads a backslash in a path as a slash.
        "/admin/\\..\\..\\account/",
        "/admin/\\../account/",
        "/admin/\n//evil.example",
        "/admin/?q=" + "a" * 3000,
    ],
)
def test_a_return_address_outside_the_panel_is_refused(raw):
    assert safe_panel_path(raw, fallback="/admin/") == "/admin/"


def test_a_panel_address_keeps_its_filters_and_row():
    address = f"{OFFERS}?q=netflix&supplier=demo-store&page=2#offer-41"
    assert safe_panel_path(address) == address


def test_a_backslash_in_a_search_is_only_text():
    address = f"{OFFERS}?q=a\\b"
    assert safe_panel_path(address) == address


def test_the_return_address_survives_the_link_that_carries_it():
    address = f"{OFFERS}?q=chat gpt&section=ai#offer-41"
    product = reverse("admin:catalog_product_change", args=[7])
    link = with_return_to(f"{product}?tab=plans#plans", address)
    assert link.startswith(product) and link.endswith("#plans")
    request = RequestFactory().get(link.partition("#")[0])
    assert request.GET["tab"] == "plans"
    assert read_return_to(request) == address


def test_an_unsafe_return_address_is_left_off_the_link():
    product = reverse("admin:catalog_product_change", args=[7])
    assert with_return_to(product, "//evil.example/") == product
