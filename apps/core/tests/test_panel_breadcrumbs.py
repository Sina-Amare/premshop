import re
from html import unescape

import pytest
from django.conf import settings
from django.contrib import admin
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Plan, Product, SupplierSnapshot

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


def test_a_name_that_is_a_pages_title_is_cut_at_its_own_end(client):
    category = Category.objects.create(name="هوش مصنوعی", slug="crumb-title")
    product = Product.objects.create(name="Claude Pro", slug="crumb-title", category=category)
    plan = Plan.objects.create(product=product, title="۱ ماهه", cost_price=1, sale_price=2)
    SupplierSnapshot.objects.create(key="light", display_name="Light Store and a long name")
    client.force_login(User.objects.create_superuser("crumbs@example.test"))

    def direction(name, *args):
        page = client.get(reverse(f"admin:catalog_product_supplier{name}", args=args))
        return re.findall(
            r'<span( dir="\w+")? class="[^"]*">([^<]*)</span>\s*</h1>', page.content.decode()
        )[0]

    # A Latin name reads its own way, a name of two parts the page's, a sentence as ever.
    assert direction("_detail", "light") == (
        ' dir="auto"',
        "\u2068Light Store and a long name\u2069",
    )
    assert direction("_watch_plan", plan.pk) == (
        ' dir="rtl"',
        "\u2068Claude Pro\u2069، ۱ ماهه",
    )
    assert direction("_changes")[0] == ""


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
