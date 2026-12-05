"""The panel's shell on the server side: the palette's cache, the way out, the error pages."""

from __future__ import annotations

import re

import pytest
from django.conf import settings
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Product
from apps.orders import holiday

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator(client) -> User:
    user = User.objects.create_superuser("shell@example.test", phone="09120001111")
    client.force_login(user)
    return user


def test_the_palette_does_not_serve_one_language_in_the_other(client, operator):
    """Unfold caches a search by user and term alone, so a product found in
    Persian came back with its Persian labels after the switch to English."""
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    Product.objects.create(category=category, name="Claude Pro", slug="claude-pro")
    term = {"s": "claude"}

    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "fa"
    persian = client.get(reverse("admin:search"), term).content.decode()
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    english = client.get(reverse("admin:search"), term).content.decode()

    assert "Claude Pro" in persian and "Claude Pro" in english
    assert "محصول" in persian and "محصول" not in english


def test_a_custom_page_ends_its_breadcrumbs_with_its_own_title(client, operator):
    """The holiday and report pages hand Unfold their model's options, so their
    crumbs stopped at «سفارش‌ها» and never named the page itself."""
    crumb = re.compile(r'min-w-0 truncate tracking-tight">\s*(.*?)\s*</', re.S)
    for name, title in (
        ("admin:orders_order_holiday", "تعطیلی فروشگاه"),
        ("admin:orders_order_report", "گزارش سفارش‌ها"),
    ):
        crumbs = crumb.findall(client.get(reverse(name)).content.decode())
        assert crumbs[-1] == title and len(crumbs) >= 2, (name, crumbs)


def test_the_holiday_banner_does_not_link_to_the_page_it_is_on(client, operator):
    holiday.start(actor=operator, expected_latest=None)
    elsewhere = client.get(reverse("admin:index")).content.decode()
    on_page = client.get(reverse("admin:orders_order_holiday")).content.decode()
    assert "holiday-banner-link" in elsewhere, "positive control: the link is drawn elsewhere"
    assert "data-holiday-banner" in on_page and "holiday-banner-link" not in on_page
