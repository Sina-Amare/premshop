from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from apps.catalog import plan_matching
from apps.catalog.models import (
    Category,
    Plan,
    PlanSupplierLink,
    Product,
    SupplierItem,
    SupplierSnapshot,
)

pytestmark = pytest.mark.django_db


def make_product(name: str, *titles: str, aliases: str = "", status: str = "draft") -> Product:
    category, _ = Category.objects.get_or_create(slug="ai", defaults={"name": "هوش مصنوعی"})
    product = Product.objects.create(
        category=category,
        name=name,
        slug=name.lower().replace(" ", "-").replace("+", "p"),
        aliases=aliases,
        status=status,
    )
    for order, title in enumerate(titles or ("۱ ماهه",)):
        Plan.objects.create(
            product=product,
            title=title,
            duration_days=90 if title == "۳ ماهه" else 30,
            cost_price=Decimal(100_000),
            sale_price=Decimal(200_000),
            sort_order=order,
        )
    return product


def make_offer(name: str, **fields: Any) -> SupplierItem:
    supplier, _ = SupplierSnapshot.objects.get_or_create(key="shop", defaults={"currency": "USD"})
    return SupplierItem.objects.create(
        supplier=supplier,
        product_id=f"p{SupplierItem.objects.count()}",
        name=name,
        search_text=name.lower(),
        price_amount=Decimal("2"),
        price_currency="USD",
        usd_equivalent_price=Decimal("2"),
        **fields,
    )


@pytest.mark.parametrize(
    ("name", "days"),
    [
        ("Netflix Premium 1 Month (24H Warranty)", 30),
        ("Design Suite 1M (1DW)", 30),
        ("Course Library 12M (5DW)", 365),
        ("Drawing Tool 3000 Slot 3 Năm", 1095),
        ("Chat Plus 12 tháng|BHF", 365),
        ("ACC CẤP MEET PRO 14D - BHF", 14),
        ("Claude API, 10M tokens", None),
        ("Netflix (7D warranty)", None),
        ("Gift Account $100", None),
    ],
)
def test_an_offers_length_is_read_from_its_name(name: str, days: int | None) -> None:
    assert plan_matching.offer_duration_days(SupplierItem(name=name)) == days


def test_the_suppliers_own_length_wins_over_the_name() -> None:
    item = SupplierItem(name="Netflix 1 Month", duration_days=90)
    assert plan_matching.offer_duration_days(item) == 90


def test_suggestions_follow_the_brand_and_not_a_shared_last_word() -> None:
    make_product("Canva Pro")
    make_product("WhatsApp Business")
    make_product("Claude Pro")
    names = [p.name for p in plan_matching.product_choices(make_offer("Canva Business 3M"))]
    assert names == ["Canva Pro"]


def test_the_closest_name_comes_first() -> None:
    make_product("YouTube Music")
    make_product("YouTube Premium")
    offer = make_offer("YOUTUBE PREMIUM 3M, email activation")
    assert [p.name for p in plan_matching.product_choices(offer)] == [
        "YouTube Premium",
        "YouTube Music",
    ]


def test_an_operators_search_name_brings_its_product() -> None:
    make_product("ChatGPT Plus", aliases="چت جی‌پی‌تی، gpt، openai")
    for name in ("GPT PRO SEAT 1M (W7D)", "CHAT GPT BUSINESS SLOT"):
        assert [p.name for p in plan_matching.product_choices(make_offer(name))] == ["ChatGPT Plus"]


def test_a_drafts_plans_are_offered_with_their_length_and_suppliers() -> None:
    make_product("Published", status="active")
    draft = make_product("Netflix", "۱ ماهه", "۳ ماهه")
    month, quarter = draft.plans.order_by("sort_order")
    offer = make_offer("Netflix 3 months")
    PlanSupplierLink.objects.create(plan=month, supplier_item=offer, priority=1)
    (choice,) = plan_matching.product_choices(offer, linked_plan_ids={month.pk})
    assert (choice.name, choice.status) == ("Netflix", "draft")
    assert [(p.id, p.linked_here, p.supplier_count, p.same_duration) for p in choice.plans] == [
        (month.pk, True, 1, False),
        (quarter.pk, False, 0, True),
    ]


def test_a_search_replaces_the_suggestions() -> None:
    make_product("Netflix", aliases="نتفلیکس")
    make_product("Spotify Premium")
    offer = make_offer("Netflix 1 Month")
    found = plan_matching.product_choices(offer, query="spotify")
    assert [p.name for p in found] == ["Spotify Premium"]
    assert [p.name for p in plan_matching.product_choices(offer, query="نتفلیکس")] == ["Netflix"]


def test_the_first_offer_search_falls_back_to_the_brand() -> None:
    make_offer("Dropbox 2TB 1 Year")
    make_offer("Zoom Pro 14D")
    assert plan_matching.default_offer_query(make_product("Dropbox Plus")) == "Dropbox"
    assert plan_matching.default_offer_query(make_product("Zoom Pro")) == "Zoom Pro"
    assert plan_matching.default_offer_query(make_product("Kodi")) == "Kodi"


def test_the_queue_of_plans_without_a_supplier_goes_around() -> None:
    first = make_product("A", "۱ ماهه", "۳ ماهه")
    second = make_product("B")
    a1, a3 = first.plans.order_by("sort_order")
    b1 = second.plans.get()
    assert plan_matching.next_plan_without_supplier() == a1
    assert plan_matching.next_plan_without_supplier(a1) == a3
    PlanSupplierLink.objects.create(plan=a3, supplier_item=make_offer("A 3M"), priority=1)
    assert plan_matching.next_plan_without_supplier(a1) == b1
    assert plan_matching.next_plan_without_supplier(b1) == a1
    assert plan_matching.plans_without_supplier().count() == 2
    PlanSupplierLink.objects.create(plan=a1, supplier_item=make_offer("A 1M"), priority=1)
    assert plan_matching.next_plan_without_supplier(b1) is None


def test_suggestions_cost_the_same_for_a_large_shop(django_assert_num_queries: Any) -> None:
    offer = make_offer("Netflix 1 Month")
    for number in range(12):
        make_product(f"Netflix {number}")
    with django_assert_num_queries(3):
        plan_matching.product_choices(offer)
