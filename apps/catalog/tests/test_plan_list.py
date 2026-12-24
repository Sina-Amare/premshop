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
    """The plan's own switch is on here, and nobody can buy it."""
    make("Gone Pro", Product.Status.UNAVAILABLE)
    client.force_login(admin_user)

    body = client.get(reverse("admin:catalog_plan_changelist")).content.decode()

    assert "وضعیت فروش" in body and "محصول: ناموجود" in body
    assert "در حال فروش" not in body.split("<tbody", 1)[1]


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


def test_home_attention_links_match_the_counted_plans(client, admin_user):
    now = timezone.now()
    for i in range(9):
        make(
            f"Ending {i}",
            Product.Status.ACTIVE,
            promo_price=Decimal("1000000"),
            promo_ends_at=now + timedelta(hours=12),
        )
    make("Later Sale", Product.Status.ACTIVE, promo_price=Decimal("1000000"),
         promo_ends_at=now + timedelta(days=3))  # fmt: skip
    make("Zero Stock", Product.Status.ACTIVE, stock_quantity=0)
    make("Unavailable Plan", Product.Status.ACTIVE, is_available=False)
    make("Draft Plan", Product.Status.DRAFT, is_available=False)
    client.force_login(admin_user)
    plan_list = reverse("admin:catalog_plan_changelist")
    home = client.get(reverse("admin:index"))
    assert home.context["attention"]["ending_total"] == 9
    assert len(home.context["attention"]["ending"]) == 8
    assert home.context["attention"]["sold_out_total"] == 2
    assert f'href="{plan_list}?promo=ending"' in home.content.decode()
    assert f'href="{plan_list}?public_stock=out"' in home.content.decode()
    ending = client.get(plan_list, {"promo": "ending"}).context["cl"].result_list
    assert len(ending) == 9 and all(p.product.name.startswith("Ending") for p in ending)
    stock = client.get(plan_list, {"public_stock": "out"}).context["cl"].result_list
    assert {p.product.name for p in stock} == {"Zero Stock", "Unavailable Plan"}
