"""The header's department row."""

import re

import pytest
from django.urls import reverse

from apps.catalog.models import Category, Plan, Product

pytestmark = pytest.mark.django_db


def department(index: int) -> Category:
    category = Category.objects.create(name=f"دسته {index}", slug=f"dept-{index}", sort_order=index)
    product = Product.objects.create(
        category=category, name=f"Product {index}", slug=f"product-{index}", status="active"
    )
    Plan.objects.create(product=product, title="۱ ماهه", cost_price=1, sale_price=100000)
    return category


def all_products_tab(html: str) -> str:
    found = re.search(r'<summary class="v-all"[^>]*>', html)
    assert found, "the header has no all-products tab"
    return found.group()


def test_the_all_products_tab_is_current_on_a_department_the_row_does_not_show(client):
    categories = [department(index) for index in range(1, 10)]

    beyond = client.get(reverse("category", args=[categories[8].slug])).content.decode()
    shown = client.get(reverse("category", args=[categories[0].slug])).content.decode()

    assert "aria-current" in all_products_tab(beyond)
    assert "aria-current" not in all_products_tab(shown)
