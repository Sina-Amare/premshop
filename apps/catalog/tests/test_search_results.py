"""A broad search shows the first page of matches and says so, instead of printing the cap as a count."""

import pytest
from django.urls import reverse

from apps.catalog.models import Category, Plan, Product
from apps.catalog.views import SEARCH_RESULT_CAP

pytestmark = pytest.mark.django_db


def catalogue(count: int) -> None:
    category = Category.objects.create(name="سرگرمی", slug="fun")
    for index in range(count):
        product = Product.objects.create(
            category=category,
            name=f"Alpha {index}",
            slug=f"alpha-{index}",
            status=Product.Status.ACTIVE,
        )
        Plan.objects.create(product=product, title="۱ ماهه", cost_price=1, sale_price=100000)


@pytest.mark.parametrize(
    ("count", "capped"), [(SEARCH_RESULT_CAP, False), (SEARCH_RESULT_CAP + 1, True)]
)
def test_the_results_say_when_they_are_only_the_first_page(client, count, capped):
    catalogue(count)

    response = client.get(reverse("search"), {"q": "alpha"})
    body = response.content.decode()

    assert response.context["capped"] is capped
    assert len(response.context["results"]) == SEARCH_RESULT_CAP
    assert ("برای نتیجه‌ی دقیق‌تر، نام کامل‌تری بنویسید" in body) is capped
    assert ("۵۰ محصول</p>" in body) is not capped
