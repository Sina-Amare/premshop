"""The panel's shell on the server side: the palette's cache, the way out, the error pages."""

from __future__ import annotations

import re

import pytest
from django.conf import settings
from django.contrib import admin
from django.test import Client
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


SHOP_CHROME = ("v-search", "v-footer", "/account/")


def test_leaving_the_panel_ends_at_the_panels_sign_in(client, operator):
    response = client.post(reverse("admin:logout"))
    assert response.status_code == 302 and response["Location"] == reverse("admin:login")


def test_a_refused_panel_page_is_the_panels_own_with_no_shop_chrome(client):
    staff = User.objects.create_user("limited@example.test", "x", is_staff=True)
    client.force_login(staff)
    response = client.get(reverse("admin:orders_order_report"))
    body = response.content.decode()
    assert response.status_code == 403
    assert "nav-sidebar" in body, "positive control: the panel's frame"
    assert f'href="{reverse("admin:index")}"' in body and "بازگشت به پنل مدیریت" in body
    assert not [mark for mark in SHOP_CHROME if mark in body]


def test_a_missing_panel_page_leads_back_to_the_panel(client, operator):
    response = client.get("/admin/does-not-exist/")
    body = response.content.decode()
    assert response.status_code == 404
    assert "این صفحه را پیدا نکردیم" in body and "بازگشت به پنل مدیریت" in body
    assert not [mark for mark in SHOP_CHROME if mark in body]
    shop = client.get("/no-such-shop-page/")
    assert shop.status_code == 404 and "صفحه‌ی اصلی فروشگاه" in shop.content.decode()


def test_a_stale_panel_sign_in_form_keeps_the_login_layout(db):
    body = Client(enforce_csrf_checks=True).post(reverse("admin:login"), {}).content.decode()
    assert "این فرم دیگر کار نمی‌کند" in body and "بازگشت به پنل مدیریت" in body
    assert "nav-sidebar" not in body and not [mark for mark in SHOP_CHROME if mark in body]


def test_the_sidebar_names_an_account_by_its_number_in_persian_digits(client, operator):
    body = client.get(reverse("admin:index")).content.decode()
    assert "۰۹۱۲۰۰۰۱۱۱۱" in body and "09120001111" not in body


def test_the_sidebar_leaves_the_digits_of_an_address_alone(client):
    client.force_login(User.objects.create_superuser("digit7@example.test"))
    assert "digit7@example.test" in client.get(reverse("admin:index")).content.decode()


def test_page_numbers_are_spaced_on_their_inline_end(client, operator, monkeypatch):
    """Unfold's pr-2 and pr-4 are the right side, which in RTL is the side before the
    next number, so the last one touched the count's hyphen."""
    monkeypatch.setattr(admin.site._registry[User], "list_per_page", 2)
    for n in range(4):
        User.objects.create_user(f"page{n}@example.test")
    body = client.get(reverse("admin:accounts_user_changelist")).content.decode()
    assert "panel-page-num--last" in body and "pr-4" not in body and "pr-2" not in body
