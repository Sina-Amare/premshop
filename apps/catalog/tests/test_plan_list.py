"""The plans list: the product's own state beside each plan, and the discounted ones on a click."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Category, Plan, Product

pytestmark = pytest.mark.django_db


def make(name: str, status: str, **plan_fields) -> Plan:
    category, _ = Category.objects.get_or_create(name="هوش مصنوعی", slug="ai")
    product = Product.objects.create(
        category=category,
        name=name,
        slug=name.lower().replace(" ", "-"),
        short_description="اشتراک",
        delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT,
        status=status,
    )
    plan_fields.setdefault("cost_price", Decimal("900000"))
    plan_fields.setdefault("sale_price", Decimal("1450000"))
    return Plan.objects.create(product=product, title="۱ ماهه", **plan_fields)


def test_a_plan_shows_whether_its_product_is_selling(client, admin_user):
    make("Gone Pro", Product.Status.UNAVAILABLE)
    client.force_login(admin_user)

    body = client.get(reverse("admin:catalog_plan_changelist")).content.decode()

    assert "وضعیت محصول" in body and "ناموجود" in body


def test_the_home_tile_opens_only_the_plans_at_a_discounted_price(client, admin_user):
    now = timezone.now()
    make("On Sale", Product.Status.ACTIVE, promo_price=Decimal("1000000"),
         promo_starts_at=now - timedelta(days=1))  # fmt: skip
    make("Full Price", Product.Status.ACTIVE)
    client.force_login(admin_user)

    home = client.get(reverse("admin:index")).content.decode()
    url = reverse("admin:catalog_plan_changelist") + "?promo=running"
    body = client.get(url).content.decode()

    assert f'href="{url}"' in home
    assert "On Sale" in body and "Full Price" not in body
