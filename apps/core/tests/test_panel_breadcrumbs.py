import re
from html import unescape

import pytest
from django.conf import settings
from django.contrib import admin
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Plan, Product

pytestmark = pytest.mark.django_db

# The first crumb of the header the panel's header_title.html draws.
CRUMB = re.compile(r'min-w-0 truncate tracking-tight">\s*(.*?)\s*</', re.S)


@pytest.mark.parametrize("language", ["fa", "en"])
def test_every_sidebar_page_names_its_sidebar_group_as_its_breadcrumbs_root(client, language):
    client.force_login(User.objects.create_superuser("crumbs@example.test"))
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
    pages = 0
    for group in settings.UNFOLD["SIDEBAR"]["navigation"]:
        for item in group["items"]:
            response = client.get(str(item["link"]))
            assert response.status_code == 200, item["link"]
            root = CRUMB.search(response.content.decode())
            # «خانه» is the panel's root, so its crumb is the panel's own name.
            home = str(item["link"]) == reverse("admin:index")
            expected = str(admin.site.index_title) if home else str(group["title"])
            assert root and unescape(root[1]) == expected, (item["link"], root and root[1])
            pages += 1
    assert pages >= 10, "positive control: the sidebar's pages were walked"


@pytest.mark.parametrize(("language", "direction"), [("fa", "rtl"), ("en", "ltr")])
def test_a_plans_crumb_reads_product_first_in_the_pages_direction(client, language, direction):
    category = Category.objects.create(name="هوش مصنوعی", slug="crumb-ai")
    product = Product.objects.create(name="Claude Pro", slug="crumb-claude", category=category)
    plan = Plan.objects.create(product=product, title="۱ ماهه", cost_price=1, sale_price=2)
    client.force_login(User.objects.create_superuser("crumbs@example.test"))
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
    page = client.get(reverse("admin:catalog_plan_delete", args=[plan.pk])).content.decode()
    crumb = re.search(r'dir="(\w+)" class="[^"]*truncate[^"]*">\s*\u2068Claude Pro\u2069', page)
    assert crumb and crumb[1] == direction
