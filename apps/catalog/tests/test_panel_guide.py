"""The panel's guide and the line that says what a page is for."""

import re
from html import unescape

import pytest
from django.conf import settings
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User

pytestmark = pytest.mark.django_db

GUIDE = "/admin/guide/"
MENU = [item for group in settings.UNFOLD["SIDEBAR"]["navigation"] for item in group["items"]]


@pytest.fixture
def owner(client):
    client.force_login(User.objects.create_superuser("owner@example.test"))
    return client


def staff(*permissions: str) -> Client:
    user = User.objects.create_user("colleague@example.test", is_staff=True)
    for permission in permissions:
        app, codename = permission.split(".")
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label=app, codename=codename)
        )
    client = Client()
    client.force_login(user)
    return client


def content(client: Client, address: str = GUIDE) -> str:
    response = client.get(address)
    assert response.status_code == 200, address
    return unescape(response.content.decode())


def body(page: str) -> str:
    return page.split('<div class="guide-page">', 1)[1].split("</main>", 1)[0]


def links(page: str) -> set[str]:
    return set(re.findall(r'href="([^"#]+)"', body(page)))


def test_every_page_of_the_menu_says_what_it_is_for(owner):
    guide = body(content(owner))
    for item in MENU:
        address = str(item["link"])
        assert str(item["about"]) in guide, address
        page = content(owner, address)
        assert page.count(f'<p class="panel-about panel-about--header">{item["about"]}</p>') == 1
        # The guide opens at the entry of the page it was asked from.
        anchor = re.search(r'class="panel-help" href="/admin/guide/#([\w-]+)"', page)
        assert anchor and f'<div id="{anchor[1]}">' in guide, address


def test_a_record_of_a_page_does_not_repeat_the_line_of_its_list(owner):
    page = content(owner, reverse("admin:catalog_product_add"))
    assert "panel-about" not in page
    assert 'href="/admin/guide/#admin-catalog-product"' in page


def test_every_way_of_the_guide_leads_to_a_page(owner):
    found = links(content(owner))
    assert len(found) > len(MENU)
    for link in found:
        assert owner.get(link).status_code == 200, link


def test_the_guide_names_only_what_the_account_may_open():
    client = staff("orders.view_order", "orders.change_order")
    guide = content(client)
    for link in links(guide):
        assert client.get(link).status_code == 200, link
    assert "سفارش، از پرداخت تا تحویل" in guide
    # Nothing about suppliers, products or refunds, which this account does not see.
    for word in ("تأمین‌کننده", "محصول جدید، از ساخت تا فروش", "بازپرداخت‌های در انتظار واریز"):
        assert word not in body(guide), word


def test_the_guide_is_for_staff_only(client):
    assert client.get(GUIDE).status_code == 302
    client.force_login(User.objects.create_user("customer@example.test"))
    assert client.get(GUIDE).status_code == 302


@pytest.mark.parametrize(
    ("typed", "address"),
    [
        ("راهنما", GUIDE),
        ("تعویض", "/admin/orders/order/?tab=claims"),
        ("پیش نویس", "/admin/catalog/product/?status__exact=draft"),
    ],
)
def test_the_search_knows_the_guide_and_its_jobs(owner, typed, address):
    page = content(owner, f"{reverse('admin:search')}?s={typed}")
    assert f'href="{address}"' in page
