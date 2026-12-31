"""Which supplier a plan is bought from: one the operator keeps by hand, and the cheapest."""

# ruff: noqa: F811

from __future__ import annotations

import random
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.utils import timezone

from apps.catalog import supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    SupplierAlert,
    SupplierItem,
    SupplierSnapshot,
)
from apps.catalog.supplier_watch import HandOffer
from apps.catalog.terms_fields import HandOfferForm
from apps.catalog.tests.test_plan_follows_supplier import (  # noqa: F401
    Suppliers,
    _check,
    _link,
    _now,
    _state,
    order,
    suppliers,
)
from apps.catalog.tests.test_supplier_watch import _make_plan

pytestmark = pytest.mark.django_db
PAGE = "https://market.example/itm/chatgpt-plus-3-months/6298"


@pytest.fixture
def plan(suppliers: Suppliers) -> Plan:
    """Sold for three million, with half a million to be left of it. One dollar is 100,000."""
    supplier_feed.save_shared_usdt_rate(100_000)
    made = _make_plan(cost_price=2_000_000, sale_price=3_000_000)
    Plan.objects.filter(pk=made.pk).update(min_profit=500_000)
    made.refresh_from_db()
    return made


def by_hand(plan: Plan, price: str = "22", **more: Any) -> PlanSupplierLink:
    offer = HandOffer(**{"url": PAGE, "price": Decimal(price), "currency": "USD", **more})
    return supplier_watch.add_hand_link(plan.pk, offer, user=None)


def cheapest(plan: Plan) -> None:
    supplier_watch.set_buys_cheapest(plan.pk, True)


def price_of(plan: Plan) -> int:
    plan.refresh_from_db()
    return int(plan.effective_price)


# --- kept by hand --------------------------------------------------------------------------


def test_a_link_kept_by_hand_keeps_the_plan_on_sale_when_the_others_run_out(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("one", 20, 5), suppliers.says("two", 21, 5))
    by_hand(plan)
    assert _now(plan) == (2_000_000, 5, "one")
    suppliers.says("one", 20, 0)
    suppliers.says("two", 21, 0)
    cost, stock, used = _now(plan)
    assert (cost, stock) == (2_200_000, None), "no list counts it, so nothing limits the sale"
    assert used not in {"one", "two"}
    assert plan.is_in_stock and _state(plan) == supplier_watch.FROM_A_BACKUP
    told = SupplierAlert.objects.latest("pk")
    assert "خودتان وارد کرده‌اید" in told.body_html and not told.silent
    suppliers.says("one", 20, 3)
    assert _now(plan) == (2_000_000, 3, "one"), "and it gives way again"


def test_it_costs_what_was_typed_and_raises_the_price_like_any_other(
    suppliers: Suppliers, plan: Plan
) -> None:
    by_hand(plan, "30")
    assert _now(plan)[0] == 3_000_000
    assert price_of(plan) == 3_500_000


def test_a_price_in_dollars_follows_the_rate_and_one_in_toman_does_not(
    suppliers: Suppliers, plan: Plan
) -> None:
    dollars = by_hand(plan)
    supplier_feed.save_shared_usdt_rate(110_000)
    _check()
    assert _now(plan)[0] == 2_420_000
    toman = HandOffer(url=PAGE, price=Decimal(1_900_000), currency=supplier_feed.TOMAN)
    supplier_watch.set_hand_offer(dollars.pk, toman, user=None)
    assert _now(plan)[0] == 1_900_000
    supplier_feed.save_shared_usdt_rate(120_000)
    _check()
    assert _now(plan)[0] == 1_900_000


def test_it_never_grows_old_and_is_out_only_by_the_operators_word(
    suppliers: Suppliers, plan: Plan
) -> None:
    link = by_hand(plan)
    _check(timedelta(days=60))
    assert _now(plan)[1] is None and plan.is_in_stock
    assert not SupplierAlert.objects.exists()
    offer = HandOffer(url=PAGE, price=Decimal(22), currency="USD", has_it=False)
    supplier_watch.set_hand_offer(link.pk, offer, user=None)
    assert _now(plan)[1] == 0 and not plan.is_in_stock
    assert _state(plan) == supplier_watch.OUT_OF_STOCK
    supplier_watch.set_hand_offer(link.pk, HandOffer(PAGE, Decimal(22), "USD"), user=None)
    assert _now(plan)[1] is None and plan.is_in_stock


def test_neither_its_address_nor_a_changed_plan_asks_for_a_confirmation(
    suppliers: Suppliers, plan: Plan
) -> None:
    by_hand(plan)  # its address says three months, the plan is one
    Plan.objects.filter(pk=plan.pk).update(duration_days=14)
    _check()
    assert _now(plan)[1] is None
    supply = supplier_watch.supply_now(plan)
    assert supply is not None
    assert supplier_watch.link_state(supply.link_evals[0]).key == "ready"


def test_it_is_in_no_list_of_the_suppliers_offers(suppliers: Suppliers, plan: Plan) -> None:
    by_hand(plan)
    found, _counts = supplier_feed.query_supplier_items(q="")
    assert not list(found)
    assert not SupplierItem.objects.filter(is_active=True).exists()


def test_an_order_leads_to_the_page_to_buy_from(suppliers: Suppliers, plan: Plan) -> None:
    from apps.orders.supply import plan_sources

    _link(plan, suppliers.says("dear", 20, 3), suppliers.says("cheap", 15, 3))
    by_hand(plan, "2200000", currency=supplier_feed.TOMAN)
    cheapest(plan)
    suppliers.says("cheap", 15, 0)
    suppliers.says("dear", 20, 0)
    plan.refresh_from_db()
    (first, *_), count = plan_sources(supplier_watch.supply_now(plan), "/")
    assert (count, first.offer_url, first.is_by_hand, first.offer_id) == (3, PAGE, True, "")
    assert first.is_current and "۲,۲۰۰,۰۰۰" in first.price and not first.estimate
    suppliers.says("cheap", 15, 3)
    suppliers.says("dear", 20, 3)
    shown, _count = plan_sources(supplier_watch.supply_now(plan), "/")
    assert [source.supplier for source in shown][:2] == ["cheap", "dear"]


def test_a_price_in_toman_needs_no_rate(suppliers: Suppliers, plan: Plan) -> None:
    from apps.catalog import supplier_watch_admin

    _link(plan, suppliers.says("one", 20, 5))
    by_hand(plan, "2500000", currency=supplier_feed.TOMAN)
    supply = supplier_watch.supply_now(plan)
    assert supply is not None
    kept = supply.link_evals[1]
    assert not supplier_watch_admin._waits_for_rate(kept)
    assert "ثبت نشده" not in supplier_watch_admin._why_not_used(kept)


def test_the_operators_name_for_the_seller_stays(suppliers: Suppliers, plan: Plan) -> None:
    link = by_hand(plan)
    seller = SupplierSnapshot.objects.get(pk=link.supplier_item.supplier_id)
    supplier_feed.update_supplier_profile(
        seller.key, display_name="Their name", kind=seller.kind, handle="https://market.example"
    )
    offer = HandOffer(PAGE, Decimal(23), "USD")
    supplier_watch.set_hand_offer(link.pk, offer, user=None)
    by_hand(plan, url="https://market.example/another/7")
    names = {kept.supplier_item.supplier.label for kept in supplier_watch.plan_links([plan.pk])}
    assert names == {"Their name"}

    # Its last page is gone, and a new one is still theirs. Free text in an address breaks nothing.
    supplier_feed.create_supplier(
        display_name="Notes", kind=SupplierSnapshot.Kind.WEBSITE, handle="[ask on the phone"
    )
    for kept in supplier_watch.plan_links([plan.pk]):
        supplier_watch.remove_plan_link(kept.pk)
    again = by_hand(plan, url="https://www.market.example/zz")
    assert again.supplier_item.supplier.label == "Their name"
    bot = by_hand(plan, url="https://t.me/SomeShopBot").supplier_item.supplier
    assert by_hand(plan, url="https://t.me/someshopbot/5").supplier_item.supplier == bot


@pytest.mark.parametrize(
    ("page", "seller"),
    [
        ("https://t.me/some_seller/12", "@some_seller"),
        ("https://t.me/c/111/5", "t.me/c/111"),
        ("https://t.me/joinchat/AbCd", "t.me/joinchat/AbCd"),
        ("https://t.me/+AbCdEf", "t.me/+AbCdEf"),
        ("https://www.market.example/a", "market.example"),
    ],
)
def test_the_seller_is_read_from_the_page(page: str, seller: str) -> None:
    assert supplier_watch._seller_of(page)[0] == seller


def test_two_plans_share_the_site_and_the_same_page_is_not_added_twice(
    suppliers: Suppliers, plan: Plan
) -> None:
    by_hand(plan)
    other = Plan.objects.create(
        product=plan.product, title="دو ماهه", duration_days=60, cost_price=1, sale_price=9_000_000
    )
    by_hand(other)
    assert SupplierSnapshot.objects.count() == 1
    with pytest.raises(supplier_watch.WatchServiceError):
        by_hand(plan)
    assert plan.supplier_links.count() == 1


def test_an_edit_can_move_it_to_another_site(suppliers: Suppliers, plan: Plan) -> None:
    link = by_hand(plan)
    offer = HandOffer("https://t.me/SomeShopBot", Decimal(25), "USD")
    supplier_watch.set_hand_offer(link.pk, offer, user=None)
    link.refresh_from_db()
    supplier = link.supplier_item.supplier
    assert supplier.label == "@SomeShopBot"
    assert supplier.kind == SupplierSnapshot.Kind.TELEGRAM_BOT
    assert _now(plan)[0] == 2_500_000


def test_an_offer_a_supplier_sends_cannot_be_edited_by_hand(
    suppliers: Suppliers, plan: Plan
) -> None:
    (link,) = _link(plan, suppliers.says("one", 20, 5))
    with pytest.raises(supplier_watch.WatchServiceError):
        supplier_watch.set_hand_offer(link.pk, HandOffer(PAGE, Decimal(1), "USD"), user=None)
    assert _now(plan)[0] == 2_000_000


def test_taking_it_off_leaves_no_offer_behind(suppliers: Suppliers, plan: Plan) -> None:
    link = by_hand(plan)
    supplier_watch.remove_plan_link(link.pk)
    assert not SupplierItem.objects.exists()
    plan.refresh_from_db()
    assert plan.supplier_stock is None


# --- the cheapest --------------------------------------------------------------------------


def test_in_the_operators_order_a_cheaper_one_never_takes_over(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("one", 20, 5), suppliers.says("two", 21, 5))
    suppliers.says("one", 30, 5)
    assert _now(plan) == (3_000_000, 5, "one")
    assert price_of(plan) == 3_500_000


def test_a_jump_of_one_moves_the_plan_to_the_other_and_not_the_price(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("one", 20, 5), suppliers.says("two", 21, 4))
    cheapest(plan)
    assert _now(plan) == (2_000_000, 5, "one")
    suppliers.says("one", 90, 5)
    assert _now(plan) == (2_100_000, 4, "two")
    assert price_of(plan) == 3_000_000
    assert _state(plan) == supplier_watch.FROM_THE_FIRST, "it is what the operator asked for"
    told = SupplierAlert.objects.latest("pk")
    assert told.title.startswith("رفتن به ارزان‌ترین تأمین‌کننده")
    assert told.acknowledged_at is not None, "nothing is asked of the operator"


def test_one_that_becomes_cheaper_takes_over(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("one", 20, 5), suppliers.says("two", 21, 4))
    cheapest(plan)
    suppliers.says("two", 15, 4)
    assert _now(plan) == (1_500_000, 4, "two")
    suppliers.says("two", 20, 4)
    assert _now(plan) == (2_000_000, 5, "one"), "between two of one price the order decides"


def test_turning_it_on_and_off_acts_at_once(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("one", 20, 5), suppliers.says("two", 15, 4))
    assert _now(plan)[2] == "one"
    cheapest(plan)
    assert _now(plan)[2] == "two"
    supplier_watch.set_buys_cheapest(plan.pk, False)
    assert _now(plan)[2] == "one"


def test_the_cheapest_that_ran_out_is_passed_and_its_successor_raises_the_price(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("one", 27, 5), suppliers.says("two", 20, 4))
    cheapest(plan)
    assert _now(plan) == (2_000_000, 4, "two")
    suppliers.says("two", 20, 0)
    assert _now(plan) == (2_700_000, 5, "one")
    assert price_of(plan) == 3_200_000
    assert plan.sale_price == 3_200_000, "it ran out, so the price has come to stay"


def test_a_cheaper_one_that_is_only_unclear_raises_the_price_for_the_time_being(
    suppliers: Suppliers, plan: Plan
) -> None:
    cheapest(plan)
    _link(plan, suppliers.says("two", 20, 4), suppliers.says("one", 27, 5))
    suppliers.mumbles("two")  # its price cannot be read
    assert _now(plan) == (2_700_000, 5, "one")
    assert price_of(plan) == 3_200_000 and plan.sale_price == 3_000_000
    _check()
    assert price_of(plan) == 3_200_000 and plan.sale_price == 3_000_000
    suppliers.says("two", 20, 4)
    assert _now(plan) == (2_000_000, 4, "two")
    assert price_of(plan) == 3_000_000


def test_one_that_was_never_confirmed_is_nobodys_cheapest(suppliers: Suppliers, plan: Plan) -> None:
    short = suppliers.says("short", 5, 9, name="ChatGPT Plus 14 days")
    _link(plan, suppliers.says("one", 27, 5), short)
    cheapest(plan)
    assert _now(plan) == (2_700_000, 5, "one")
    assert plan.sale_price == 3_200_000, "it stands in for nobody"
    assert _state(plan) == supplier_watch.FROM_THE_FIRST


def test_without_a_rate_the_dollar_prices_decide(suppliers: Suppliers, plan: Plan) -> None:
    Plan.objects.filter(pk=plan.pk).update(min_profit=None, sale_price=2_500_000)
    _link(plan, suppliers.says("dear", 28, 5), suppliers.says("cheap", 20, 5))
    cheapest(plan)
    supplier_feed.save_shared_usdt_rate(None)
    assert _now(plan) == (2_000_000, 5, "cheap")


def test_going_back_to_one_kept_by_hand_is_said_aloud(suppliers: Suppliers, plan: Plan) -> None:
    Plan.objects.filter(pk=plan.pk).update(min_profit=None)
    by_hand(plan, "25")
    _link(plan, suppliers.says("one", 20, 5))
    now = timezone.now()
    hour = timedelta(hours=1)
    Plan.objects.filter(pk=plan.pk).update(
        promo_price=2_300_000, promo_starts_at=now - hour, promo_ends_at=now + hour
    )
    _check()
    assert _now(plan)[2] == "one"
    _check(2 * hour)
    assert _now(plan)[2] != "one"
    assert not SupplierAlert.objects.latest("pk").silent


def test_one_kept_by_hand_waits_for_the_others_however_cheap_it_is(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("one", 20, 5))
    by_hand(plan, "1")
    cheapest(plan)
    assert _now(plan) == (2_000_000, 5, "one"), "nobody checks a price typed by hand"
    suppliers.says("one", 20, 0)
    assert _now(plan)[0] == 100_000


def test_without_a_least_profit_the_cheapest_is_sold_at_no_loss(
    suppliers: Suppliers, plan: Plan
) -> None:
    Plan.objects.filter(pk=plan.pk).update(min_profit=None)
    _link(plan, suppliers.says("one", 40, 5), suppliers.says("two", 25, 4))
    cheapest(plan)
    assert _now(plan) == (2_500_000, 4, "two")
    suppliers.says("two", 35, 4)
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS
    suppliers.says("one", 28, 5)
    assert _now(plan) == (2_800_000, 5, "one")


@pytest.mark.parametrize("least", [None, 500_000])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_whatever_the_lists_say_the_choice_stands_still_and_is_the_cheapest(
    suppliers: Suppliers, plan: Plan, seed: int, least: int | None
) -> None:
    """The choice reads what it wrote last, so a mistake in it would go back and forth."""
    pick = random.Random(seed)  # noqa: S311
    Plan.objects.filter(pk=plan.pk).update(min_profit=least)
    offers = [suppliers.says(key, 20, 5) for key in ("one", "two", "three")]
    _link(plan, *offers)
    hand = by_hand(plan, "28")
    cheapest(plan)
    seen = set()
    for _world in range(40):
        clear = {}
        for offer in offers:
            price, stock = pick.choice([18, 20, 25, 45, 0]), pick.choice([0, 1, 5, None])
            days, is_silent = pick.choice([30, 30, 30, 90]), pick.random() < 0.2
            SupplierItem.objects.filter(pk=offer.pk).update(
                price_amount=price,
                usd_equivalent_price=price or None,
                stock_status={0: "out_of_stock", None: "unknown"}.get(stock, "in_stock"),
                available=stock,
                name=f"ChatGPT Plus {days // 30} month",
            )
            SupplierSnapshot.objects.filter(pk=offer.supplier_id).update(
                fetched_at=timezone.now() - timedelta(hours=7 if is_silent else 0),
                last_error_code="timeout" if is_silent else "",
            )
            if price and stock and days == 30 and not is_silent:
                clear[offer.pk] = price
        has_it = pick.random() < 0.7
        SupplierItem.objects.filter(pk=hand.supplier_item_id).update(
            stock_status="in_stock" if has_it else "out_of_stock"
        )
        _check()
        settled = _now(plan), _state(plan), SupplierAlert.objects.count(), price_of(plan)
        seen.add(_state(plan))
        _check()
        again = _now(plan), _state(plan), SupplierAlert.objects.count(), price_of(plan)
        assert again == settled
        if least is not None:
            assert not plan.is_in_stock or plan.effective_price >= plan.cost_price + least
        elif plan.is_in_stock:
            assert plan.cost_price <= plan.effective_price
        lowest = min(clear.values(), default=None)
        if lowest is not None and (least is not None or lowest <= 30):
            assert plan.cost_price == lowest * 100_000
            assert plan.is_in_stock
    assert len(seen) >= 3


# --- what is typed -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "currency", "price"),
    [
        ("۶٫۵", "USD", "6.5"),
        ("6.50", "USD", "6.5"),
        ("$1,250", "USD", "1250"),
        ("۶۵۰٬۰۰۰", "IRT", "650000"),
        ("۶۵۰،۰۰۰", "IRT", "650000"),
        ("1 650 000", "IRT", "1650000"),
        ("1\u00a0650\u202f000", "IRT", "1650000"),
        ("\u200e$ 6.5\u200f", "USD", "6.5"),
        ("6,5", "USD", None),
        ("6,50", "USD", None),
        ("6,500", "USD", None),
        ("650000", "USD", None),
        ("6.5", "IRT", None),
        ("0", "USD", None),
        ("-6", "USD", None),
        ("1e3", "USD", None),
    ],
)
def test_a_price_is_read_as_it_was_meant(typed: str, currency: str, price: str | None) -> None:
    form = HandOfferForm(
        None,
        {"hand-url": PAGE, "hand-price": typed, "hand-currency": currency, "hand-has_it": "on"},
    )
    assert form.is_valid() == (price is not None), form.errors
    if price is not None:
        assert form.offer() == HandOffer(PAGE, Decimal(price), currency)


@pytest.mark.parametrize("url", ["javascript:alert(1)", "ftp://market.example/a", "@seller", ""])
def test_only_a_web_page_is_taken(url: str) -> None:
    form = HandOfferForm(None, {"hand-url": url, "hand-price": "6", "hand-currency": "USD"})
    assert len(form.errors["url"]) == 1
