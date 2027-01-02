"""The panel's guide and the line that says what a page is for."""

import re
from html import unescape

import pytest
from django.conf import settings
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.panel_guide import WAYS
from apps.catalog.tests.test_supplier_watch import _make_plan
from apps.orders.tests.conftest import buyer as buyer
from apps.orders.tests.conftest import encryption_keys as encryption_keys
from apps.orders.tests.conftest import plan as plan
from apps.orders.tests.test_delivery import deliver, queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_replacement import claim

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
        # In the header, and as the page's first line where the header has no room for it.
        for place in ("header", "page"):
            line = f'<p class="panel-about panel-about--{place}">{item["about"]}</p>'
            assert page.count(line) == 1, (address, place)
        assert 'class="panel-help" href="/admin/guide/"' in page, address


def test_a_record_of_a_page_does_not_repeat_the_line_of_its_list(owner):
    page = content(owner, reverse("admin:catalog_product_add"))
    assert "panel-about" not in page and 'class="panel-help"' in page


def test_every_way_of_the_guide_leads_to_a_page(owner):
    found = links(content(owner))
    assert len(found) > len(MENU)
    for link in found:
        assert owner.get(link).status_code == 200, link


@pytest.mark.django_db(transaction=True)
def test_the_way_of_an_order_quotes_the_buttons_of_its_page(client, buyer, plan, operator):
    """Each word in quotation marks stands on the page, so the owner finds what the guide names."""
    order, item = queued(buyer, plan, operator)
    client.force_login(operator)
    address = reverse("admin:orders_order_change", args=[order.pk])
    seen = content(client, address)
    deliver(item, operator)
    seen += content(client, address)
    claim(item, operator)
    seen += content(client, address)
    steps = "".join(str(text) for _title, rights, way in WAYS if rights for text, _job in way)
    quoted = re.findall("«([^»]+)»", steps)
    assert "ثبت مشکل مشتری یا اصلاح اطلاعات تحویل" in quoted and "لغو و بازپرداخت" in quoted
    for label in quoted:
        assert re.search(rf">\s*{label}\s*<", seen), label


def test_the_ways_of_the_catalogue_quote_the_labels_of_its_pages(owner):
    plan = _make_plan(status="draft")
    pages = [
        reverse("admin:catalog_product_change", args=[plan.product_id]),
        reverse("admin:catalog_product_supplier_watch"),
    ]
    seen = "".join(content(owner, page) for page in pages)
    steps = "".join(str(text) for _title, rights, way in WAYS if not rights for text, _job in way)
    quoted = re.findall("«([^»]+)»", steps)
    assert {"انتخاب تأمین‌کننده", "نیازمند بررسی"} <= {*quoted}
    for label in quoted:
        assert re.search(rf">\s*{label}\s*<", seen), label


def test_the_guide_names_only_what_the_account_may_open():
    client = staff("orders.view_order", "orders.change_order", "orders.change_orderitem")
    guide = content(client)
    for link in links(guide):
        assert client.get(link).status_code == 200, link
    assert "سفارش، از پرداخت تا تحویل" in guide
    # Nothing about suppliers, products or refunds, which this account does not see.
    for word in ("تأمین‌کننده", "محصول جدید، از ساخت تا فروش", "بازپرداخت‌های در انتظار واریز"):
        assert word not in body(guide), word


@pytest.mark.parametrize(
    ("right", "hidden"),
    [
        ("orders.view_order", ("سفارش، از پرداخت تا تحویل", "تعویض یا بازپرداخت")),
        ("catalog.view_product", ("تکمیل و انتشار پیش‌نویس‌ها", "محصول جدید، از ساخت تا فروش")),
    ],
)
def test_an_account_that_may_only_look_is_not_told_how_to_change(right, hidden):
    guide = body(content(staff(right)))
    for words in hidden:
        assert words not in guide, words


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
