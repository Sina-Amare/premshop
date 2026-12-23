from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from apps.catalog import plan_matching, supplier_feed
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


@pytest.mark.parametrize(
    ("values", "step"),
    [
        ({"duration_days": 28}, "month"),
        ({"duration_days": 7}, "under_month"),
        ({"duration_label": "3 months"}, "months_3"),
        ({"name": "Resend Pro 12m"}, "year"),
        ({"name": "SurfShark 2-month slot"}, "other"),
        ({"name": "Notion Plus 2 years (1-year warranty)"}, "over_year"),
        ({"duration_label": "Lifetime"}, "over_year"),
        # Neither a warranty, nor credits, nor a range is a length.
        ({"name": "Office Permanent with 2-year warranty"}, "unknown"),
        ({"name": "API 200M Tokens"}, "unknown"),
        ({"duration_label": "6-7 days"}, "unknown"),
    ],
)
def test_the_length_filter_puts_an_offer_in_one_step(values: dict[str, Any], step: str) -> None:
    assert plan_matching.length_step(SupplierItem(**values)) == step


def test_the_length_in_the_name_wins_over_the_suppliers_own_field() -> None:
    # Where the two disagree, the field counted something else: here the tokens, as months.
    item = SupplierItem(name="Codex API, 500M tokens, 14 days", duration_days=15_000)
    assert plan_matching.offer_duration_days(item) == 14


def suggested(offer: SupplierItem, **asked: Any) -> list[str]:
    return [product.name for product in plan_matching.product_choices(offer, **asked).products]


def test_suggestions_follow_the_brand_and_not_a_shared_last_word() -> None:
    make_product("Canva Pro")
    make_product("WhatsApp Business")
    make_product("Claude Pro")
    assert suggested(make_offer("Canva Business 3M")) == ["Canva Pro"]


def test_the_closest_name_comes_first() -> None:
    make_product("YouTube Music")
    make_product("YouTube Premium")
    offer = make_offer("YOUTUBE PREMIUM 3M, email activation")
    assert suggested(offer) == ["YouTube Premium", "YouTube Music"]


def test_an_operators_search_name_brings_its_product() -> None:
    make_product("ChatGPT Plus", aliases="چت جی‌پی‌تی، gpt، openai")
    for name in ("GPT PRO SEAT 1M (W7D)", "CHAT GPT BUSINESS SLOT"):
        assert suggested(make_offer(name)) == ["ChatGPT Plus"]


def test_the_suppliers_category_names_a_product_its_offer_does_not() -> None:
    make_product("Spotify Premium")
    make_product("Netflix")
    assert suggested(make_offer("Individual 12M (NW)", upstream_category="Spotify")) == [
        "Spotify Premium"
    ]
    # What the offer calls itself comes before where it is kept.
    assert suggested(make_offer("Netflix 1M", upstream_category="Spotify")) == ["Netflix"]


def test_a_drafts_plans_are_offered_with_their_length_and_suppliers() -> None:
    make_product("Published", status="active")
    draft = make_product("Netflix", "۱ ماهه", "۳ ماهه")
    month, quarter = draft.plans.order_by("sort_order")
    offer = make_offer("Netflix 3 months")
    PlanSupplierLink.objects.create(plan=month, supplier_item=offer, priority=1)
    (choice,) = plan_matching.product_choices(offer, linked_plan_ids={month.pk}).products
    assert (choice.name, choice.status) == ("Netflix", "draft")
    assert [(p.id, p.linked_here, p.supplier_count, p.same_duration) for p in choice.plans] == [
        (month.pk, True, 1, False),
        (quarter.pk, False, 0, True),
    ]


def test_a_search_replaces_the_suggestions() -> None:
    make_product("Netflix", aliases="نتفلیکس")
    make_product("Spotify Premium")
    offer = make_offer("Netflix 1 Month")
    assert suggested(offer, query="spotify") == ["Spotify Premium"]
    assert suggested(offer, query="نتفلیکس") == ["Netflix"]


def test_a_search_says_whether_a_product_has_the_name_or_is_only_close_to_it() -> None:
    make_product("Perplexity Pro")
    make_product("Plex Pass")
    make_product("Netflix")
    offer = make_offer("Anything")
    plex = plan_matching.product_choices(offer, query="plex")
    # «plex» is inside «Perplexity» too, so the product that is called Plex comes first.
    assert [p.name for p in plex.products][0] == "Plex Pass"
    assert plex.is_exact
    misspelled = plan_matching.product_choices(offer, query="netflxi")
    assert not misspelled.is_exact, [p.name for p in misspelled.products]


def test_the_first_offer_search_falls_back_to_the_brand() -> None:
    make_offer("Dropbox 2TB 1 Year")
    make_offer("Zoom Pro 14D")
    assert plan_matching.default_offer_query(make_product("Dropbox Plus")) == "Dropbox"
    assert plan_matching.default_offer_query(make_product("Zoom Pro")) == "Zoom Pro"
    assert plan_matching.default_offer_query(make_product("Kodi")) == "Kodi"


def test_the_first_offer_search_never_takes_a_word_for_a_brand() -> None:
    make_offer("Perplexity Pro 1M")
    make_offer("Codex API, 3 days after activation")
    make_offer("Gemini Pro 1M")
    offer = make_offer("OTP number")
    offer.search_text = "otp number for gemini, advanced users and paypal"
    offer.save(update_fields=["search_text"])
    # Neither a piece of another name nor a plain word in the middle of one.
    assert plan_matching.default_offer_query(make_product("Plex")) == "Plex"
    assert plan_matching.default_offer_query(make_product("After Effects")) == "After Effects"
    # An offer called Gemini is nearer than one that mentions both words in its text.
    assert plan_matching.default_offer_query(make_product("Gemini Advanced")) == "Gemini"


def test_an_offer_is_ranked_by_the_name_first_and_the_length_second() -> None:
    product = make_product("Adobe Creative Cloud", "۱ ماهه")
    plan = product.plans.get()
    rank = plan_matching.closeness_to(plan)
    names = (
        "Adobe Creative Cloud 1 Month",
        "Adobe Creative Cloud",
        "Adobe Creative Cloud 12 Months",
        "Adobe Express 1 Month",
        "Canva Pro 1 Month",
    )
    ranks = [rank(SupplierItem(name=name)) for name in names]
    assert ranks == sorted(set(ranks)), dict(zip(names, ranks, strict=True))
    assert ranks[0] == 0
    assert not plan_matching.names_differ(plan, SupplierItem(name="Adobe Express 1 Month"))
    assert plan_matching.names_differ(plan, SupplierItem(name="Canva Pro 1 Month"))


@pytest.mark.parametrize(
    ("name", "differs"),
    [("Netflix 1 Month", False), ("Netflix", False), ("Netflix 3 Months", True)],
)
def test_a_length_differs_only_when_both_are_known(name: str, differs: bool) -> None:
    plan = make_product("Netflix").plans.get()
    assert plan_matching.lengths_differ(plan, SupplierItem(name=name)) is differs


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


def test_the_queue_offers_what_can_be_connected_before_what_nobody_sells(
    django_assert_num_queries: Any,
) -> None:
    here = make_product("Canva Pro").plans.get()
    make_product("Mastodon")
    make_product("Medium Membership")
    netflix = make_product("Netflix").plans.get()
    make_offer("Netflix Premium 1 Month")
    with django_assert_num_queries(3):
        left = plan_matching.unsupplied_after(here)
    assert (left.following, left.remaining, left.offered) == (netflix, 3, 1)
    # An offer that left its supplier's list cannot be connected.
    SupplierItem.objects.update(is_active=False)
    left = plan_matching.unsupplied_after(here)
    assert left.following is not None
    assert (left.following.product.name, left.remaining, left.offered) == ("Mastodon", 3, 0)


def test_a_product_is_on_offer_when_its_own_search_finds_it() -> None:
    make_offer("Dropbox 2TB Family", upstream_category="Storage")
    make_offer("1 Month Ultra", upstream_category="Gemini")
    SupplierItem.objects.filter(upstream_category="Gemini").update(search_text="1 month gemini")
    make_offer("ChatGPT Plus after activation")
    names = ["Dropbox Plus", "Gemini Advanced", "ChatGPT Plus", "After Effects", "Zoom Pro"]
    products = {make_product(name).pk: name for name in names}
    offered = plan_matching.products_on_offer(products)
    assert {products[pk] for pk in offered} == {"Dropbox Plus", "Gemini Advanced", "ChatGPT Plus"}
    for product in Product.objects.all():
        query = supplier_feed.whole_words_q(plan_matching.default_offer_query(product))
        assert SupplierItem.objects.filter(query).exists() is (product.pk in offered), product.name


def test_suggestions_cost_the_same_for_a_large_shop(django_assert_num_queries: Any) -> None:
    offer = make_offer("Netflix 1 Month")
    for number in range(12):
        make_product(f"Netflix {number}")
    with django_assert_num_queries(3):
        plan_matching.product_choices(offer)
