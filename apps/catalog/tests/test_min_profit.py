"""A plan's least profit: the site's price goes up with the supplier's, by as much as it must."""

# ruff: noqa: F811

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.core import signing
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog import pricing, supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    PlanWatchState,
    Product,
    SupplierAlert,
    SupplierItem,
)
from apps.catalog.tests.test_admin import catalogue, operator  # noqa: F401
from apps.catalog.tests.test_plan_follows_supplier import (  # noqa: F401
    Suppliers,
    _check,
    _deliver,
    _link,
    _now,
    _pay,
    _state,
    clock,
    order,
    suppliers,
)
from apps.catalog.tests.test_plan_form_supply import both_forms, box, form_of, warnings_of
from apps.catalog.tests.test_supplier_watch import _make_plan
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.formatting import panel_toman
from apps.orders.models import DiscountCode, OrderItem

pytestmark = pytest.mark.django_db


@pytest.fixture
def plan(suppliers: Suppliers) -> Plan:
    """Sold for three million, with half a million to be left of it. One dollar is 100,000."""
    supplier_feed.save_shared_usdt_rate(100_000)
    made = _make_plan(cost_price=2_000_000, sale_price=3_000_000)
    Plan.objects.filter(pk=made.pk).update(min_profit=500_000)
    made.refresh_from_db()
    return made


def _site(plan: Plan) -> int:
    return int(Plan.objects.get(pk=plan.pk).effective_price)


def test_the_price_goes_up_with_the_supplier_and_stays(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    _link(plan, suppliers.says("main", 20, 9))
    seen = []
    for dollars in (20, 25, 28, 23, 30):
        suppliers.says("main", dollars, 9)
        seen.append(_site(plan))
        if dollars == 28:
            sold = order(plan)
            assert (sold.price_snapshot, sold.cost_snapshot) == (3_300_000, 2_800_000)
    assert seen == [3_000_000, 3_000_000, 3_300_000, 3_300_000, 3_500_000]


def test_three_suppliers_in_the_operators_order(suppliers: Suppliers, plan: Plan) -> None:
    Plan.objects.filter(pk=plan.pk).update(sale_price=3_400_000, min_profit=1_000_000)
    _link(
        plan,
        suppliers.says("first", 20, 9),
        suppliers.says("second", 22, 9),
        suppliers.says("third", 26, 9),
    )
    assert (_now(plan)[2], _site(plan)) == ("first", 3_400_000)
    suppliers.says("first", 25, 9)
    assert (_now(plan)[2], _site(plan)) == ("first", 3_500_000), "the order goes before the price"
    suppliers.says("first", 25, 0)
    assert (_now(plan)[2], _site(plan)) == ("second", 3_500_000)
    suppliers.says("second", 22, 0)
    assert (_now(plan)[2], _site(plan)) == ("third", 3_600_000)
    suppliers.says("third", 26, 0)
    assert (_now(plan)[1], _state(plan)) == (0, supplier_watch.OUT_OF_STOCK)


@pytest.mark.parametrize("dollars", [31, 90, 900])
def test_no_price_stops_the_sale(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem], dollars: int
) -> None:
    _link(plan, suppliers.says("main", 20, 9))
    suppliers.says("main", dollars, 9)
    cost = dollars * 100_000
    assert _now(plan) == (cost, 9, "main")
    assert (_site(plan), _state(plan)) == (cost + 500_000, supplier_watch.FROM_THE_FIRST)
    assert order(plan).price_snapshot == cost + 500_000


def test_a_price_without_stock_behind_it_raises_nothing(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("main", 20, 9))
    suppliers.says("main", 9_999, 0)
    plan.refresh_from_db()
    assert (plan.sale_price, plan.cost_price, plan.supplier_stock) == (3_000_000, 2_000_000, 0)
    plan.max_quantity, plan.min_profit = 2, Decimal(600_000)
    plan.save()
    assert _site(plan) == 3_000_000
    suppliers.says("main", 27, 9)
    assert (_now(plan), _site(plan)) == ((2_700_000, 9, "main"), 3_300_000)


def test_a_raised_price_is_a_whole_thousand_that_the_column_holds(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 28.1234, 9))
    assert (_now(plan), _site(plan)) == ((2_812_340, 9, "main"), 3_313_000)
    plan.refresh_from_db()
    most = pricing.with_least_profit(plan, plan.sale_price, supplier_watch.MAX_TOMAN)
    Plan.objects.filter(pk=plan.pk).update(sale_price=most)
    assert _site(plan) == 999_999_999_000


def test_without_a_least_profit_nothing_changes(suppliers: Suppliers, plan: Plan) -> None:
    Plan.objects.filter(pk=plan.pk).update(min_profit=None)
    _link(plan, suppliers.says("main", 28, 9))
    assert (_site(plan), _state(plan)) == (3_000_000, supplier_watch.FROM_THE_FIRST)
    suppliers.says("main", 31, 9)
    assert (_site(plan), _state(plan)) == (3_000_000, supplier_watch.STOPPED_FOR_LOSS)


def test_a_discount_keeps_the_least_profit_too(suppliers: Suppliers, plan: Plan) -> None:
    Plan.objects.filter(pk=plan.pk).update(promo_price=2_600_000)
    _link(plan, suppliers.says("main", 20, 9))
    shown = []
    for dollars in (20, 23, 28):
        suppliers.says("main", dollars, 9)
        now = Plan.objects.get(pk=plan.pk)
        shown.append((int(now.effective_price), int(now.sale_price), now.discount_percent))
    assert shown == [
        (2_600_000, 3_000_000, 13),
        (2_800_000, 3_000_000, 6),
        (3_300_000, 3_300_000, 0),
    ]
    assert not Plan.objects.get(pk=plan.pk).promotion_is_active


def test_the_operator_hears_of_every_raise_once(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("main", 25, 9), suppliers.says("spare", 29, 9))
    told = SupplierAlert.objects.filter(plan=plan)
    assert not told.exists()

    suppliers.says("main", 25.1, 9)  # 0.4%: too small a move to be told for itself
    alert = told.get()
    assert (alert.kind, alert.silent) == (SupplierAlert.Kind.PRICE_HIKE, True)
    assert "قیمت سایت بالا رفت (از ۳,۰۰۰,۰۰۰ تومان به ۳,۰۱۰,۰۰۰ تومان)" in alert.title
    assert "قیمت سایت از ۳,۰۰۰,۰۰۰ تومان به ۳,۰۱۰,۰۰۰ تومان رسید." in alert.body_html
    assert "سود هر فروش: ۵۰۰,۰۰۰ تومان" in alert.body_html

    suppliers.says("main", 28, 9)
    assert told.count() == 2 and not told.latest("pk").silent, "a big one rings"
    suppliers.says("main", 28, 0)
    assert told.count() == 3, "the change of supplier tells of its raise itself"
    assert "به ۳,۴۰۰,۰۰۰ تومان رسید." in told.latest("pk").body_html


def _alerts(plan: Plan) -> list[str]:
    return [one.body_html for one in SupplierAlert.objects.filter(plan=plan).order_by("pk")]


def _stored(plan: Plan) -> int:
    return int(Plan.objects.get(pk=plan.pk).sale_price)


@pytest.mark.parametrize("ending", ["never paid", "sent"])
def test_an_order_that_takes_the_last_unit_raises_the_price_for_the_time_being(
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    operator: User,
    clock: Any,
    ending: str,
) -> None:
    _link(plan, suppliers.says("first", 20, 1), suppliers.says("second", 60, 9))
    clock.shift(60)
    item = order(plan)
    _check()
    assert (_now(plan)[2], _site(plan), _stored(plan)) == ("second", 6_500_000, 3_000_000)
    assert "قیمت سایت از ۳,۰۰۰,۰۰۰ تومان به ۶,۵۰۰,۰۰۰ تومان رسید." in _alerts(plan)[-1]
    assert "این قیمت موقتی است" in _alerts(plan)[-1]
    if ending == "never paid":
        clock.shift(timedelta(hours=2, minutes=1))
    else:
        _pay(item, operator)
        _deliver(item, operator)
        clock.shift(300)
        suppliers.says("first", 20, 1)
    _check()
    assert (_now(plan)[2], _site(plan)) == ("first", 3_000_000)
    assert "قیمت سایت از ۶,۵۰۰,۰۰۰ تومان به ۳,۰۰۰,۰۰۰ تومان رسید." in _alerts(plan)[-1]


def test_a_price_for_the_time_being_that_comes_to_stay_is_told(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    _link(plan, suppliers.says("first", 20, 1), suppliers.says("second", 60, 9))
    order(plan)
    _check()
    told = len(_alerts(plan))
    suppliers.says("first", 20, 0)
    assert (_site(plan), _stored(plan)) == (6_500_000, 6_500_000)
    assert len(_alerts(plan)) == told + 1 and "موقتی" not in _alerts(plan)[-1]
    _check()
    assert len(_alerts(plan)) == told + 1, "and once"


@pytest.mark.parametrize("second", [5, None])
def test_a_first_supplier_whose_price_is_a_mistake_raises_nothing_for_good(
    suppliers: Suppliers, plan: Plan, second: int | None
) -> None:
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 60, second))
    suppliers.says("first", 0, 5)
    # The one that does not say how many it has comes after the one that has five.
    assert _now(plan)[2] == ("second" if second else "first")
    assert _stored(plan) == 3_000_000
    suppliers.says("first", 20, 5)
    assert (_now(plan), _site(plan)) == ((2_000_000, 5, "first"), 3_000_000)


@pytest.fixture
def stopgap(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem], clock: Any
) -> Callable[[], None]:
    """The first supplier's only unit is in an unpaid order, and the second one stands in at
    6,500,000. What it gives ends the order's hold."""
    _link(plan, suppliers.says("first", 20, 1), suppliers.says("second", 60, 9))
    clock.shift(60)
    order(plan)
    _check()
    assert (_now(plan)[2], _site(plan), _stored(plan)) == ("second", 6_500_000, 3_000_000)

    def let_go() -> None:
        clock.shift(timedelta(hours=2, minutes=1))
        _check()

    return let_go


@pytest.mark.parametrize("slip", [{"name": "ChatGPT Plus 3 months"}, {"min_quantity": 5}])
def test_an_offer_that_does_not_fit_for_one_list_raises_nothing_for_good(
    suppliers: Suppliers, plan: Plan, slip: dict[str, Any]
) -> None:
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 60, 9))
    offer = suppliers.lists["first"][0]
    was = dict(offer)
    offer.update(slip)
    suppliers.read("first")
    assert (_now(plan)[2], _site(plan), _stored(plan)) == ("second", 6_500_000, 3_000_000)
    assert "این قیمت موقتی است" in _alerts(plan)[-1]
    offer.clear()
    offer.update(was)
    suppliers.read("first")
    assert (_now(plan)[2], _site(plan)) == ("first", 3_000_000)


def test_a_price_for_the_time_being_ends_without_a_rate_too(
    plan: Plan, stopgap: Callable[[], None], order: Callable[..., OrderItem]
) -> None:
    supplier_feed.save_shared_usdt_rate(None)
    assert _site(plan) == 6_500_000, "the second one still stands in"
    stopgap()
    assert (_now(plan)[2], _site(plan)) == ("first", 3_000_000)
    assert "موقتی" not in _alerts(plan)[-1]
    assert order(plan).price_snapshot == 3_000_000


def test_a_price_for_the_time_being_ends_when_the_one_standing_in_runs_out(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 60, 5))
    suppliers.says("first", 0, 5)
    assert _site(plan) == 6_500_000
    suppliers.says("second", 60, 0)
    assert (_now(plan)[2], _site(plan)) == ("first", 3_000_000)


def test_a_price_for_the_time_being_ends_with_the_last_supplier(
    plan: Plan, stopgap: Callable[[], None]
) -> None:
    first, second = PlanSupplierLink.objects.filter(plan=plan).order_by("priority")
    for link in (second, first):
        supplier_watch.remove_plan_link(link.pk)
    assert _site(plan) == 3_000_000


@pytest.mark.parametrize("way", ["removed", "no longer fits", "another delivery"])
def test_a_price_for_the_time_being_ends_when_nobody_is_left_who_fits(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem], way: str
) -> None:
    first, second = _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 60, 9))
    suppliers.lists["first"][0]["name"] = "ChatGPT Plus 3 months"
    suppliers.read("first")
    assert (_now(plan)[2], _site(plan)) == ("second", 6_500_000)
    if way == "removed":
        supplier_watch.remove_plan_link(second.pk)
    elif way == "no longer fits":
        suppliers.lists["second"][0]["name"] = "ChatGPT Plus 3 months"
        suppliers.read("second")
    else:
        SupplierItem.objects.update(access_type="ready_account")
        delivery = Product.DeliveryType.ON_CUSTOMER_ACCOUNT
        Product.objects.filter(pk=plan.product_id).update(delivery_type=delivery)
        supplier_watch.settle_after_edit(plan.product_id)
    assert (_now(plan)[2], _site(plan)) == ("", 3_000_000)
    assert order(plan).price_snapshot == 3_000_000


def test_a_plan_that_loses_its_last_supplier_keeps_the_least_profit(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    link = _link(plan, suppliers.says("main", 20, 9))[0]
    suppliers.says("main", 20, 0)
    _send(client, plan, new_min_profit="1500000")
    supplier_watch.remove_plan_link(link.pk)
    assert (_site(plan), _stored(plan)) == (3_500_000, 3_500_000)


def test_removing_a_supplier_that_is_not_used_ends_no_price(
    suppliers: Suppliers, plan: Plan, stopgap: Callable[[], None]
) -> None:
    spare = _link(plan, suppliers.says("third", 30, 0))[0]
    supplier_feed.save_shared_usdt_rate(None)
    supplier_watch.remove_plan_link(spare.pk)
    assert (_now(plan)[2], _site(plan)) == ("second", 6_500_000), "what a unit last cost"
    stopgap()
    assert _site(plan) == 3_000_000


def _type(client: Client, plan: Plan, page: int, **typed: str) -> Any:
    """Save the plan with these boxes changed: in its product, on its own form, or (2) with the
    boxes of the supply page."""
    if page == 2:
        return _send(client, plan, **{f"new_{name}": value for name, value in typed.items()})
    url, form = both_forms(plan)[page]
    data = form_of(client, url, form)
    for name, value in typed.items():
        data[box(data, plan, name)] = [value]
    return client.post(url, data, follow=True)


@pytest.fixture
def gone_back(suppliers: Suppliers, plan: Plan) -> None:
    """The second supplier stood in at 60 dollars and ran out, and the first is in use again with
    a price that nobody can read."""
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 60, 5))
    suppliers.says("first", 0, 5)
    assert (_now(plan)[2], _site(plan)) == ("second", 6_500_000)
    suppliers.says("second", 60, 0)


def test_the_cost_goes_back_with_the_one_that_stood_in(
    client: Client,
    operator: User,
    plan: Plan,
    gone_back: None,
    order: Callable[..., OrderItem],
) -> None:
    assert (_now(plan), _site(plan)) == ((2_000_000, 5, "first"), 3_000_000)
    assert order(plan).cost_snapshot == 2_000_000
    _type(client, plan, 2, sale_price="2800000")
    assert (_site(plan), _stored(plan)) == (2_800_000, 2_800_000)
    Plan.objects.filter(pk=plan.pk).update(promo_price=2_600_000)
    assert _site(plan) == 2_600_000

    said = _messages(_type(client, plan, 1, cost_price="2400000"))
    assert (_site(plan), _stored(plan)) == (2_900_000, 2_800_000), "what they know it costs"
    assert "۲,۹۰۰,۰۰۰" in said and "موقتی" not in said


@pytest.mark.parametrize("page", [0, 1, 2])
def test_emptying_the_least_profit_closes_no_sale(
    client: Client, operator: User, plan: Plan, gone_back: None, page: int
) -> None:
    _type(client, plan, page, min_profit="")
    assert Plan.objects.get(pk=plan.pk).min_profit is None
    assert (_now(plan)[:2], _state(plan)) == ((2_000_000, 5), supplier_watch.FROM_THE_FIRST)


@pytest.mark.parametrize("page", [0, 1, 2])
def test_emptying_the_least_profit_while_one_stands_in(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan, page: int
) -> None:
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 60, 5))
    suppliers.says("first", 0, 5)
    _type(client, plan, page, min_profit="")
    assert (_now(plan), _site(plan)) == ((2_000_000, 5, "first"), 3_000_000)


def _empty(client: Client, plan: Plan, page: int, **typed: str) -> None:
    """Empty the least profit. The supply page wants to hear that the loss is meant."""
    if page == 2:
        _send(client, plan, new_min_profit="", confirm_loss="3000000")
    else:
        _type(client, plan, page, min_profit="", **typed)
    assert Plan.objects.get(pk=plan.pk).min_profit is None


@pytest.mark.parametrize("page", [0, 1, 2])
@pytest.mark.parametrize("unread", ["never", "at once", "later"])
def test_a_least_profit_emptied_and_set_again_finds_the_plans_own_cost(
    client: Client,
    operator: User,
    suppliers: Suppliers,
    plan: Plan,
    stopgap: Callable[[], None],
    order: Callable[..., OrderItem],
    page: int,
    unread: str,
) -> None:
    """The one that stands in asks 6,000,000, and without a least profit that stops the sale."""
    if unread == "at once":
        supplier_feed.save_shared_usdt_rate(None)
    _empty(client, plan, page)
    if page != 2:
        assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS
        with pytest.raises(ValidationError):
            order(plan)
    if unread == "later":
        supplier_feed.save_shared_usdt_rate(None)
    _type(client, plan, page, min_profit="500000")
    assert (_now(plan)[0], _site(plan), _stored(plan)) == (6_000_000, 6_500_000, 3_000_000)
    stopgap()
    assert (_now(plan)[2], _stored(plan)) == ("first", 3_000_000)
    sold = order(plan)
    assert (sold.price_snapshot, sold.cost_snapshot) == (3_000_000, 2_000_000)


def test_the_supply_page_asks_about_the_loss_that_will_follow(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    """With a least profit it buys from the first one, and without one from who makes no loss."""
    _link(plan, suppliers.says("first", 35, 9), suppliers.says("second", 25, 9))
    assert (_now(plan)[2], _site(plan)) == ("first", 4_000_000)
    asked = _send(client, plan, new_min_profit="", new_sale_price="2000000")
    assert asked.status_code == 400 and Plan.objects.get(pk=plan.pk).min_profit == 500_000
    form = asked.context["price_form"]
    assert (form["loss_display"], form["cost_display"]) == ("۵۰۰,۰۰۰ تومان", "۲,۵۰۰,۰۰۰ تومان")

    _send(client, plan, new_min_profit="", new_sale_price="3000000")
    assert Plan.objects.get(pk=plan.pk).min_profit is None, "there is no loss to ask about"
    assert (_now(plan), _site(plan)) == ((2_500_000, 9, "second"), 3_000_000)


def test_a_least_profit_emptied_right_after_the_last_unit_went(
    client: Client,
    operator: User,
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
) -> None:
    """Closed until the next check, and then stopped by the price of the one that stands in."""
    _link(plan, suppliers.says("first", 20, 1), suppliers.says("second", 60, 9))
    order(plan)
    _send(client, plan, new_min_profit="")
    assert Plan.objects.get(pk=plan.pk).min_profit is None
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS


@pytest.mark.parametrize("units", [0, None])
def test_the_supply_page_asks_about_no_loss_of_a_sold_out_plan(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan, units: int | None
) -> None:
    _link(plan, suppliers.says("main", 20, 9))
    suppliers.says("main", 9_999, 0)
    suppliers.says("main", 9_999, units)
    _send(client, plan, new_min_profit="")
    assert Plan.objects.get(pk=plan.pk).min_profit is None


@pytest.mark.parametrize("page", [0, 1])
@pytest.mark.parametrize("unread", [False, True])
def test_a_least_profit_emptied_with_a_length_nobody_has(
    client: Client,
    operator: User,
    suppliers: Suppliers,
    plan: Plan,
    stopgap: Callable[[], None],
    order: Callable[..., OrderItem],
    page: int,
    unread: bool,
) -> None:
    """After this save nobody stands in any more."""
    if unread:
        suppliers.says("second", 0, 9)
    _empty(client, plan, page, duration_days="90")
    sold = order(plan)
    assert (sold.price_snapshot, sold.cost_snapshot) == (3_000_000, 2_000_000)


@pytest.mark.parametrize("page", [0, 1])
def test_the_cost_the_box_already_holds_can_be_said_with_it(
    client: Client,
    operator: User,
    suppliers: Suppliers,
    plan: Plan,
    stopgap: Callable[[], None],
    page: int,
) -> None:
    suppliers.says("second", 0, 9)
    _empty(client, plan, page, cost_price="6000000")
    assert (_now(plan)[0], _state(plan)) == (6_000_000, supplier_watch.STOPPED_FOR_LOSS)


def test_without_a_least_profit_a_stand_in_leaves_no_cost_behind_either(
    client: Client,
    operator: User,
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    clock: Any,
) -> None:
    """The first supplier is back without a price in toman, and what it asked last is known."""
    Plan.objects.filter(pk=plan.pk).update(min_profit=None)
    _link(plan, suppliers.says("first", 20, 1), suppliers.says("second", 60, 9))
    clock.shift(60)
    order(plan)
    _check()
    assert (_now(plan)[0], _state(plan)) == (6_000_000, supplier_watch.STOPPED_FOR_LOSS)
    supplier_feed.save_shared_usdt_rate(None)
    assert (_now(plan)[0], _state(plan)) == (6_000_000, supplier_watch.STOPPED_FOR_LOSS)
    clock.shift(timedelta(hours=2, minutes=1))
    for _minute in range(2):
        _check()
        assert (_now(plan)[0], _state(plan)) == (6_000_000, supplier_watch.STOPPED_FOR_LOSS)
    _type(client, plan, 1, min_profit="500000")
    sold = order(plan)
    assert (sold.price_snapshot, sold.cost_snapshot) == (3_000_000, 2_000_000)


@pytest.mark.parametrize("unread", ["price", "rate"])
def test_a_price_nobody_can_read_opens_no_sale_that_a_loss_has_stopped(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan, unread: str
) -> None:
    """The first one asked 4,000,000 when it could last be read, and the second one 3,500,000."""
    Plan.objects.filter(pk=plan.pk).update(min_profit=None)
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 35, 5))
    suppliers.says("first", 40, 5)
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS
    if unread == "price":
        suppliers.says("first", 0, 5)
        suppliers.says("second", 35, 0)
    else:
        supplier_feed.save_shared_usdt_rate(None)
    for _minute in range(2):
        _check()
        assert (_now(plan)[:2], _state(plan)) == ((3_500_000, 0), supplier_watch.STOPPED_FOR_LOSS)
    # Nobody's price is the cost now, so the operator may say it.
    for url, form in both_forms(plan):
        data = form_of(client, url, form)
        assert data[box(data, plan, "cost_price")] == ["3500000"]
    supplier_feed.save_shared_usdt_rate(100_000)
    suppliers.says("first", 20, 5)
    assert _now(plan) == (2_000_000, 5, "first")


@pytest.mark.parametrize("unread", ["price", "rate"])
def test_a_sale_that_a_loss_stopped_stays_stopped_after_everybody_ran_out(
    suppliers: Suppliers, plan: Plan, unread: str
) -> None:
    """The second one asked 4,000,000 when it could last be read. It alone is back."""
    Plan.objects.filter(pk=plan.pk).update(min_profit=None)
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 40, 5))
    suppliers.says("first", 20, 0)
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS
    suppliers.says("second", 40, 0)
    if unread == "rate":
        supplier_feed.save_shared_usdt_rate(None)
    suppliers.says("second", 0 if unread == "price" else 40, 5)
    for _minute in range(2):
        assert (_now(plan)[1], _state(plan)) == (0, supplier_watch.STOPPED_FOR_LOSS)
        _check()


@pytest.mark.parametrize("least", [None, 500_000])
def test_the_last_unit_of_a_stand_in_leaves_no_cost_behind(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem], clock: Any, least: int | None
) -> None:
    """The first one asked 2,500,000 when it could last be read, and the one between 2,000,000."""
    Plan.objects.filter(pk=plan.pk).update(min_profit=least)
    _link(plan, suppliers.says("first", 25, 5), suppliers.says("second", 20, 1))
    suppliers.says("first", 0, 5)
    assert _now(plan)[::2] == (2_000_000, "second")
    clock.shift(60)
    order(plan)
    _check()
    assert _now(plan) == (2_500_000, 5, "first")


def test_an_order_brings_no_older_cost_back(
    client: Client,
    operator: User,
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    clock: Any,
) -> None:
    """Its only supplier asked 4,000,000 when that could last be read, while it had none."""
    Plan.objects.filter(pk=plan.pk).update(min_profit=None)
    _link(plan, suppliers.says("only", 20, 5))
    suppliers.says("only", 40, 0)
    suppliers.says("only", 0, 1)
    assert (_now(plan)[:2], _state(plan)) == ((4_000_000, 0), supplier_watch.STOPPED_FOR_LOSS)
    _type(client, plan, 1, min_profit="500000")
    clock.shift(60)
    order(plan)
    _check()
    clock.shift(timedelta(hours=2, minutes=1))
    _check()
    assert (_now(plan)[:2], _site(plan)) == ((4_000_000, 1), 4_500_000)


@pytest.mark.parametrize("page", [0, 1, 2])
def test_a_least_profit_set_on_a_sold_out_plan_counts_from_no_empty_supplier(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan, page: int
) -> None:
    Plan.objects.filter(pk=plan.pk).update(min_profit=None)
    link = _link(plan, suppliers.says("main", 20, 9))[0]
    suppliers.says("main", 9_999, 0)
    _type(client, plan, page, min_profit="500000")
    assert _site(plan) == 3_000_000
    supplier_watch.remove_plan_link(link.pk)
    assert (_site(plan), _stored(plan)) == (3_000_000, 3_000_000)


def test_the_supply_page_names_no_loss_the_site_will_not_make(
    client: Client,
    operator: User,
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    clock: Any,
) -> None:
    """In the minute between an order that takes the last unit and the next check."""
    _link(plan, suppliers.says("first", 20, 1), suppliers.says("second", 60, 9))
    clock.shift(60)
    order(plan)
    assert client.get(_supply_page(plan)).context["margin"].margin_toman >= 500_000


@pytest.mark.parametrize("page", [0, 1])
@pytest.mark.parametrize("typed", [("sale_price", "3100000"), ("min_profit", "400000")])
def test_a_price_saved_with_a_length_nobody_has_is_the_one_typed(
    client: Client,
    operator: User,
    plan: Plan,
    stopgap: Callable[[], None],
    page: int,
    typed: tuple[str, str],
) -> None:
    said = _messages(_type(client, plan, page, duration_days="90", **dict([typed])))
    wanted = 3_100_000 if typed[0] == "sale_price" else 3_000_000
    assert (_site(plan), _stored(plan)) == (wanted, wanted)
    assert "۶,۵۰۰,۰۰۰" not in said


@pytest.mark.parametrize("page", [0, 1, 2])
def test_a_cost_typed_before_the_least_profit_counts(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan, page: int
) -> None:
    Plan.objects.filter(pk=plan.pk).update(min_profit=None)
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 0, 5))
    suppliers.says("first", 20, 0)
    _type(client, plan, 1, cost_price="2900000")
    said = _messages(_type(client, plan, page, min_profit="500000"))
    assert (_now(plan)[0], _site(plan)) == (2_900_000, 3_400_000)
    assert "۳,۴۰۰,۰۰۰" in said


def test_a_least_profit_set_while_one_stands_in_raises_nothing_for_good(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    Plan.objects.filter(pk=plan.pk).update(min_profit=None)
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 28, 5))
    suppliers.lists["first"][0]["name"] = "ChatGPT Plus 3 months"
    suppliers.read("first")
    assert _now(plan) == (2_800_000, 5, "second")
    said = _messages(_type(client, plan, 1, min_profit="500000"))
    assert (_site(plan), _stored(plan)) == (3_300_000, 3_000_000)
    assert "موقتی" in said
    suppliers.says("first", 0, 5)
    suppliers.says("second", 28, 0)
    assert (_now(plan), _site(plan)) == ((2_000_000, 5, "first"), 3_000_000)


@pytest.mark.parametrize("edit", ["words", "warranty"])
def test_a_discount_keeps_the_least_profit_while_the_offer_waits_for_a_word(
    suppliers: Suppliers, plan: Plan, operator: User, edit: str
) -> None:
    Plan.objects.filter(pk=plan.pk).update(promo_price=1_500_000)
    name = "ChatGPT Plus 3 months"
    link = _link(plan, suppliers.says("main", 20, 9, name=name, description="old words"))[0]
    supplier_watch.verify_plan_link(link.pk, user=operator)
    assert _site(plan) == 2_500_000
    if edit == "words":
        suppliers.says("main", 20, 9, name=name, description="new words")
    else:
        Product.objects.filter(pk=plan.product_id).update(warranty=Product.Warranty.NONE)
        supplier_watch.settle_after_edit(plan.product_id)
    assert (_now(plan), _site(plan)) == ((2_000_000, 9, ""), 2_500_000)


@pytest.mark.parametrize("spare", [(21, 0), (0, 5)])
@pytest.mark.parametrize("from_the_top", [True, False])
def test_the_order_suppliers_are_removed_in_changes_no_price(
    suppliers: Suppliers, plan: Plan, spare: tuple[int, int], from_the_top: bool
) -> None:
    Plan.objects.filter(pk=plan.pk).update(promo_price=1_500_000)
    links = _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", *spare))
    for link in links if from_the_top else reversed(links):
        supplier_watch.remove_plan_link(link.pk)
    assert (_now(plan)[:2], _site(plan)) == ((2_000_000, None), 2_500_000)


def test_the_cost_of_one_that_stood_in_is_told_as_no_loss(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan, stopgap: Callable[[], None]
) -> None:
    for link in plan.supplier_links.order_by("-priority"):
        remove = reverse("admin:catalog_product_supplier_watch_link_remove", args=[link.pk])
        assert "ضرر" not in _messages(client.post(remove, follow=True))
    left = Plan.objects.get(pk=plan.pk)
    assert (left.cost_price, left.effective_price) == (2_000_000, 3_000_000)
    assert "ضرر" not in _messages(_type(client, plan, 0, title="ماهانه"))
    listed = client.get(reverse("admin:catalog_plan_changelist")).content.decode()
    assert "۱,۰۰۰,۰۰۰ تومان" in listed.split("</thead>")[1]


def test_an_offer_that_never_fitted_makes_no_raise_pass(suppliers: Suppliers, plan: Plan) -> None:
    offer = suppliers.says("first", 20, 5)
    suppliers.lists["first"][0]["min_quantity"] = 5
    suppliers.read("first")
    _link(plan, offer, suppliers.says("second", 20, 9))
    shown = []
    for dollars in (30, 20, 28):
        suppliers.says("second", dollars, 9)
        shown.append(_site(plan))
    assert shown == [3_500_000] * 3
    assert "موقتی" not in "".join(_alerts(plan))


@pytest.mark.parametrize("corrected_by", ["the operator", "the supplier"])
@pytest.mark.parametrize("slip", [{"name": "ChatGPT Plus 3 months"}, {"min_quantity": 5}])
def test_an_offer_that_came_to_fit_makes_a_raise_pass(
    client: Client,
    operator: User,
    suppliers: Suppliers,
    plan: Plan,
    corrected_by: str,
    slip: dict[str, Any],
) -> None:
    if corrected_by == "the operator":
        Plan.objects.filter(pk=plan.pk).update(duration_days=90)
        link = _link(plan, suppliers.says("first", 20, 5))[0]
        _type(client, plan, 1, duration_days="30")
    else:
        link = _link(plan, suppliers.says("first", 20, 5, name="ChatGPT Plus 3 months"))[0]
        suppliers.says("first", 20, 5)
    link.refresh_from_db()
    assert link.verified_at is None, "nobody was asked to confirm it"
    _link(plan, suppliers.says("second", 60, 9))
    assert (_now(plan)[2], _site(plan)) == ("first", 3_000_000)
    fits = dict(suppliers.lists["first"][0])
    suppliers.lists["first"][0].update(slip)
    suppliers.read("first")
    assert (_now(plan)[2], _site(plan), _stored(plan)) == ("second", 6_500_000, 3_000_000)
    assert "موقتی" in _alerts(plan)[-1]
    suppliers.lists["first"][0] = fits
    suppliers.read("first")
    assert (_now(plan)[2], _site(plan)) == ("first", 3_000_000)


def test_a_price_for_the_time_being_that_rises_says_from_where(
    suppliers: Suppliers, plan: Plan, stopgap: Callable[[], None]
) -> None:
    suppliers.says("second", 70, 9)
    assert "قیمت سایت از ۶,۵۰۰,۰۰۰ تومان به ۷,۵۰۰,۰۰۰ تومان رسید." in _alerts(plan)[-1]


def test_a_supplier_that_may_have_none_raises_no_closed_plan(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("first", 20, 0), suppliers.says("second", 60, 0))
    suppliers.says("second", 60, None)
    assert (_now(plan)[:2], _site(plan)) == ((2_000_000, 0), 3_000_000)
    suppliers.says("first", 20, 5)
    assert (_now(plan), _site(plan)) == ((2_000_000, 5, "first"), 3_000_000)


def test_a_later_message_says_the_price_an_unsent_one_did(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 60, 5))
    suppliers.says("first", 20, 0)
    suppliers.says("first", 20, 5)
    assert "قیمت سایت: ۶,۵۰۰,۰۰۰ تومان" in _alerts(plan)[-1]
    suppliers.says("first", 20, 0)
    suppliers.says("second", 60, 0)
    assert "هیچ تأمین‌کننده‌ای موجودی ندارد" in _alerts(plan)[-1]
    assert "قیمت سایت: ۶,۵۰۰,۰۰۰ تومان" in _alerts(plan)[-1]


def test_a_draft_is_not_published_at_a_price_nobody_was_told_of(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 20, 9))
    Product.objects.filter(pk=plan.product_id).update(status=Product.Status.DRAFT)
    suppliers.says("main", 24, 9)
    assert not _alerts(plan), "its supplier's moves are no news yet"
    suppliers.says("main", 40, 9)
    assert _site(plan) == 4_500_000 and len(_alerts(plan)) == 1


def test_a_cost_typed_by_hand_raises_the_price_as_well(plan: Plan) -> None:
    plan.cost_price = Decimal(2_800_000)
    plan.save(update_fields=["cost_price"])
    assert _site(plan) == 3_300_000


def test_the_customer_sees_and_pays_one_price(
    suppliers: Suppliers, plan: Plan, client: Client
) -> None:
    _link(plan, suppliers.says("main", 28, 9))
    page = client.get(plan.product.get_absolute_url()).content.decode()
    assert "۳,۳۰۰,۰۰۰" in page and "۳,۰۰۰,۰۰۰" not in page
    assert "price__was" not in page
    assert "E+6" not in page, "a script reads it as a number"
    client.post(reverse("cart-add"), {"plan": plan.pk, "quantity": 1})
    cart = client.get(reverse("cart")).content.decode()
    assert "۳,۳۰۰,۰۰۰" in cart and "۳,۰۰۰,۰۰۰" not in cart
    assert "cart-line__unit--promoted" not in cart
    for html in (page, cart):
        assert "۲,۸۰۰,۰۰۰" not in html and "۵۰۰,۰۰۰ تومان" not in html, "cost and profit are ours"


def test_a_discount_is_never_dearer_than_the_plan_without_it(plan: Plan) -> None:
    Plan.objects.filter(pk=plan.pk).update(
        cost_price=2_000_000, sale_price=3_000_500, min_profit=1_000_001, promo_price=2_500_000
    )
    assert _site(plan) == 3_000_500, "the next whole thousand is above the price itself"


def test_a_price_for_the_time_being_is_no_discount(plan: Plan, client: Client) -> None:
    Plan.objects.filter(pk=plan.pk).update(cost_price=2_800_000)
    now = Plan.objects.get(pk=plan.pk)
    assert (now.effective_price, now.sale_price) == (3_300_000, 3_000_000)
    assert (now.promotion_is_active, now.discount_percent) == (False, 0)
    client.post(reverse("cart-add"), {"plan": plan.pk, "quantity": 1})
    polled = client.get(reverse("cart-availability"), {"plan": plan.pk}).json()["options"]
    key = polled[str(plan.pk)]["price_key"]
    assert f'data-cart-price="{key}"' in client.get(reverse("cart")).content.decode()
    for page in (plan.product.get_absolute_url(), reverse("cart")):
        html = client.get(page).content.decode()
        assert "۳,۳۰۰,۰۰۰" in html and "۳,۰۰۰,۰۰۰" not in html.replace("|۳,۰۰۰,۰۰۰|", "")


def test_a_code_that_eats_a_raised_price_is_still_named(suppliers: Suppliers, plan: Plan) -> None:
    DiscountCode.objects.create(
        code="YALDA20", value=20, kind=DiscountCode.Kind.PERCENT, is_active=True
    )
    _link(plan, suppliers.says("main", 20, 9))
    suppliers.says("main", 28, 9)
    margin = supplier_watch.evaluate_plan_margin(
        Plan.objects.get(pk=plan.pk), cost=2_800_000, at=timezone.now()
    )
    assert margin.margin_toman == 500_000
    assert [int(code.net_price) for code in margin.single_unit_codes] == [2_640_000]
    assert "YALDA20" in SupplierAlert.objects.latest("pk").body_html


# --- The panel ----------------------------------------------------------------------


@pytest.mark.parametrize("page", [0, 1])
def test_the_operator_sets_it_on_both_forms_of_a_plan(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan, page: int
) -> None:
    _link(plan, suppliers.says("main", 28, 9))
    url, form = both_forms(plan)[page]
    data = form_of(client, url, form)
    assert data[box(data, plan, "min_profit")] == ["500000"]
    data[box(data, plan, "min_profit")] = ["۷۰۰۰۰۰"]
    answer = client.post(url, data, follow=True)
    assert warnings_of(answer) == []
    assert "۳,۵۰۰,۰۰۰ تومان شد تا ۷۰۰,۰۰۰ تومان سود بماند" in answer.content.decode()
    assert _site(plan) == 3_500_000
    history = client.get(reverse("admin:catalog_plan_history", args=[plan.pk])).content.decode()
    assert "حداقل سود از ۵۰۰,۰۰۰ تومان به ۷۰۰,۰۰۰ تومان" in history

    data = form_of(client, url, form)
    data[box(data, plan, "min_profit")] = [""]
    client.post(url, data, follow=True)
    plan.refresh_from_db()
    assert plan.min_profit is None and _site(plan) == 3_500_000


def _messages(answer: Any) -> str:
    return " ".join(str(one) for one in answer.context["messages"])


@pytest.mark.parametrize("page", [0, 1])
def test_a_form_says_what_became_of_the_price_typed(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan, page: int
) -> None:
    _link(plan, suppliers.says("main", 28, 9))
    url, form = both_forms(plan)[page]
    data = form_of(client, url, form)
    data[box(data, plan, "sale_price")] = ["3200000"]
    data[box(data, plan, "min_profit")] = ["900000"]
    kind, pk = ("plan", plan.pk) if page else ("product", plan.product_id)
    preview = client.post(reverse(f"admin:catalog_{kind}_preview", args=[pk]), data)
    assert "۳,۷۰۰,۰۰۰" in preview.content.decode()
    client.post(url, data, follow=True)
    history = client.get(reverse("admin:catalog_plan_history", args=[plan.pk])).content.decode()
    assert "قیمت فروش از ۳,۳۰۰,۰۰۰ تومان به ۳,۷۰۰,۰۰۰ تومان" in history
    assert "۳,۲۰۰,۰۰۰" not in history, "a price the plan never had"

    data = form_of(client, url, form)
    data[box(data, plan, "promo_price")] = ["3000000"]
    assert "۳,۷۰۰,۰۰۰ تومان شد تا ۹۰۰,۰۰۰ تومان" in _messages(client.post(url, data, follow=True))
    data = form_of(client, url, form)
    data[box(data, plan, "duration_days")] = ["31"]
    assert "سود بماند" not in _messages(client.post(url, data, follow=True))


@pytest.mark.parametrize("page", [0, 1, 2])
@pytest.mark.parametrize("change", ["least", "discount", "stock"])
def test_a_save_writes_no_price_down_that_is_for_the_time_being(
    client: Client,
    operator: User,
    suppliers: Suppliers,
    plan: Plan,
    stopgap: Callable[[], None],
    page: int,
    change: str,
) -> None:
    if change == "discount":
        Plan.objects.filter(pk=plan.pk).update(promo_price=2_600_000)
    if page == 2:
        sent = {"least": {"new_min_profit": "100000"}, "discount": {"promo_action": "clear"}}
        answer = _send(client, plan, **sent.get(change, {}))
    else:
        url, form = both_forms(plan)[page]
        data = form_of(client, url, form)
        name, value = {
            "least": ("min_profit", "100000"),
            "discount": ("promo_price", ""),
            "stock": ("stock_quantity", "50"),
        }[change]
        data[box(data, plan, name)] = [value]
        answer = client.post(url, data, follow=True)
    asked = 6_100_000 if change == "least" else 6_500_000
    assert (_site(plan), _stored(plan)) == (asked, 3_000_000)
    is_told = page == 2 or change != "stock"
    assert ("این قیمت موقتی است" in _messages(answer)) == is_told
    assert ("سود بماند" in _messages(answer)) == (page != 2 and is_told)
    stopgap()
    assert _site(plan) == 3_000_000


def test_a_new_plan_says_it_too(client: Client, operator: User, plan: Plan) -> None:
    url, form = both_forms(plan)[0]
    data = form_of(client, url, form)
    count = data["plans-TOTAL_FORMS"][0]
    data["plans-TOTAL_FORMS"] = [str(int(count) + 1)]
    for name in [name for name in data if name.startswith("plans-__prefix__")]:
        data[name.replace("__prefix__", count)] = data[name]
    typed = {
        "title": "سه‌ماهه",
        "duration_days": "90",
        "cost_price": "2500000",
        "sale_price": "3000000",
        "min_profit": "1000000",
        "max_quantity": "1",
        "is_available": "on",
        "input_type": "none",
        "telegram_required": "False",
        "sort_order": "5",
    }
    data.update({f"plans-{count}-{name}": [value] for name, value in typed.items()})
    answer = client.post(url, data, follow=True)
    assert Plan.objects.get(title="سه‌ماهه").sale_price == 3_500_000
    assert "۳,۵۰۰,۰۰۰ تومان شد تا ۱,۰۰۰,۰۰۰ تومان" in _messages(answer)


def test_an_edit_that_moves_a_plan_to_a_dearer_supplier_tells_the_operator(
    client: Client, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("first", 20, 9), suppliers.says("second", 30, 9))
    SupplierItem.objects.filter(supplier__key="first").update(access_type="ready_account")
    clerk = User.objects.create_user(phone="+989120000077", is_staff=True)
    clerk.user_permissions.set(
        Permission.objects.filter(codename__in=["view_product", "change_product"])
    )
    client.force_login(clerk, backend=PASSWORD_BACKEND)
    url, form = both_forms(plan)[0]
    data = form_of(client, url, form)
    data["delivery_type"] = [Product.DeliveryType.ON_CUSTOMER_ACCOUNT]
    client.post(url, data, follow=True)
    assert (_now(plan)[2], _site(plan)) == ("second", 3_500_000)
    assert "قیمت سایت از ۳,۰۰۰,۰۰۰ تومان به ۳,۵۰۰,۰۰۰ تومان رسید." in _alerts(plan)[-1]


@pytest.mark.parametrize("rights", [["view_plan"], ["view_plan", "add_plan"]])
def test_who_may_only_add_plans_does_not_read_it_either(
    client: Client, plan: Plan, rights: list[str]
) -> None:
    clerk = User.objects.create_user(phone="+989120000077", is_staff=True)
    may = ["view_product", "change_product", *rights]
    clerk.user_permissions.set(Permission.objects.filter(codename__in=may))
    client.force_login(clerk, backend=PASSWORD_BACKEND)
    page = client.get(reverse("admin:catalog_product_change", args=[plan.product_id]))
    assert "قیمت فروش" in page.content.decode() and "حداقل سود" not in page.content.decode()


def test_a_colleague_who_may_not_change_a_plan_does_not_read_it(client: Client, plan: Plan) -> None:
    clerk = User.objects.create_user(phone="+989120000077", is_staff=True)
    clerk.user_permissions.add(Permission.objects.get(codename="view_plan"))
    client.force_login(clerk, backend=PASSWORD_BACKEND)
    page = client.get(reverse("admin:catalog_plan_change", args=[plan.pk])).content.decode()
    assert "قیمت فروش" in page and "حداقل سود" not in page
    listed = reverse("admin:catalog_plan_changelist")
    assert client.get(listed, {"min_profit__gte": "1"}).status_code in (302, 400)


def _supply_page(plan: Plan) -> str:
    return reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])


def _send(client: Client, plan: Plan, **sent: str) -> Any:
    page = client.get(_supply_page(plan))
    form = page.context["price_form"]
    boxes = {
        "price_token": page.context["price_token"],
        "new_sale_price": form["sale"],
        "new_min_profit": form["min_profit"],
        "promo_action": "keep",
    }
    return client.post(page.context["approve_url"], {**boxes, **sent}, follow=True)


def test_the_supply_page_shows_and_sets_it(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 28, 9))
    page = client.get(_supply_page(plan))
    assert page.context["pre_code_display"] == "۳,۳۰۰,۰۰۰ تومان"
    assert page.context["margin_display"] == "۵۰۰,۰۰۰ تومان"

    saved = _send(client, plan, new_min_profit="900000")
    assert saved.status_code == 200 and _site(plan) == 3_700_000
    assert "قیمت سایت ۳,۷۰۰,۰۰۰ تومان است" in saved.content.decode()
    _send(client, plan, new_sale_price="2000000")
    assert _site(plan) == 3_700_000, "a price that leaves less is raised at once"
    _send(client, plan, new_min_profit="", new_sale_price="3000000")
    plan.refresh_from_db()
    assert plan.min_profit is None and _site(plan) == 3_000_000


def test_the_supply_page_says_the_price_also_where_nothing_is_sold(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    saved = _send(client, plan, new_sale_price="2100000")
    assert "قیمت سایت ۲,۵۰۰,۰۰۰ تومان است" in _messages(saved)
    _link(plan, suppliers.says("main", 40, 0))
    saved = _send(client, plan, new_sale_price="2200000")
    assert "قیمت سایت ۲,۵۰۰,۰۰۰ تومان است" in _messages(saved)
    # What it names while it has none is no cost, and no loss.
    assert saved.context["pre_code_display"] == "۲,۵۰۰,۰۰۰ تومان"
    assert "۴,۰۰۰,۰۰۰" not in _messages(saved) + str(saved.context["margin_display"])
    assert not saved.context["margin"].margin_toman < 0


def test_a_closed_plan_is_shown_with_no_loss_when_a_supplier_stops_counting(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("first", 20, 0), suppliers.says("second", 60, 0))
    suppliers.says("second", 60, None)
    page = client.get(_supply_page(plan))
    assert page.context["margin_display"] == "۱,۰۰۰,۰۰۰ تومان"
    listed = client.get(reverse("admin:catalog_plan_changelist")).content.decode()
    assert "ضرر" not in listed.split("</thead>")[1]


@pytest.mark.parametrize("page", [0, 1, 2])
@pytest.mark.parametrize("typed", [("min_profit", "400000"), ("sale_price", "3100000")])
def test_a_closed_plan_is_not_raised_by_one_that_may_have_none(
    client: Client,
    operator: User,
    suppliers: Suppliers,
    plan: Plan,
    page: int,
    typed: tuple[str, str],
) -> None:
    _link(plan, suppliers.says("first", 20, 5), suppliers.says("second", 60, 0))
    suppliers.says("first", 20, 0)
    suppliers.says("second", 60, None)
    if page == 2:
        _send(client, plan, **{f"new_{typed[0]}": typed[1]})
    else:
        url, form = both_forms(plan)[page]
        data = form_of(client, url, form)
        data[box(data, plan, typed[0])] = [typed[1]]
        client.post(url, data, follow=True)
    suppliers.says("second", 60, 0)
    suppliers.says("first", 20, 5)
    assert _site(plan) == (3_100_000 if typed[0] == "sale_price" else 3_000_000)


def test_only_a_supplier_that_stands_in_makes_a_price_pass(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("first", 20, 5))
    suppliers.lists["first"][0]["name"] = "ChatGPT Plus 3 months"
    suppliers.read("first")
    assert "موقتی" not in _messages(_send(client, plan, new_sale_price="2100000"))
    assert (_site(plan), _stored(plan)) == (2_500_000, 2_100_000)


def test_a_page_from_before_the_box_is_refused_politely(
    client: Client, operator: User, plan: Plan
) -> None:
    page = client.get(_supply_page(plan))
    salt = supplier_watch.PRICE_TOKEN_SALT
    seen = signing.loads(page.context["price_token"], salt=salt)
    del seen["min_profit"]
    sent = {"price_token": signing.dumps(seen, salt=salt), "new_sale_price": "3500000"}
    answer = client.post(page.context["approve_url"], {**sent, "promo_action": "keep"})
    assert answer.status_code == 400 and answer.context["approval_error"]


def test_a_page_left_open_does_not_undo_a_raise(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 20, 9))
    page = client.get(_supply_page(plan))
    sent = {
        "price_token": page.context["price_token"],
        "new_sale_price": page.context["price_form"]["sale"],
        "new_min_profit": "400000",
        "promo_action": "keep",
    }
    suppliers.says("main", 30, 9)
    suppliers.says("main", 20, 9)
    refused = client.post(page.context["approve_url"], sent)
    assert refused.status_code == 400 and "حداقل سود" in refused.context["approval_error"]
    form = refused.context["price_form"]
    assert (form["sale"], form["min_profit"]) == ("3500000", "400000"), "the one typed stays"

    Plan.objects.filter(pk=plan.pk).update(min_profit=900_000)
    sent |= {"price_token": refused.context["price_token"], "new_sale_price": "3600000"}
    sent["new_min_profit"] = "500000"
    form = client.post(page.context["approve_url"], sent).context["price_form"]
    assert (form["sale"], form["min_profit"]) == ("3600000", "900000")


def test_a_discount_held_up_says_what_customers_pay(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    Plan.objects.filter(pk=plan.pk).update(promo_price=2_600_000)
    _link(plan, suppliers.says("main", 23, 9))
    assert "قیمت سایت الان ۲,۸۰۰,۰۰۰ تومان است" in client.get(_supply_page(plan)).content.decode()
    url = reverse("admin:catalog_product_supplier_rate")
    answer = client.post(url, {"usdt_rate": "105000"}, follow=True)
    assert _site(plan) == 2_915_000 and "قیمت سایت ۱ پلن بالا رفت" in _messages(answer)


def test_a_new_rate_says_how_many_prices_it_raised(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 25, 9))
    url = reverse("admin:catalog_product_supplier_rate")
    answer = client.post(url, {"usdt_rate": "120000"}, follow=True)
    assert _site(plan) == 3_500_000
    assert "قیمت سایت ۱ پلن بالا رفت" in answer.content.decode()
    assert not SupplierAlert.objects.filter(plan=plan).exists(), "said on the page instead"


def test_a_slip_in_the_rate_can_be_undone_from_what_the_page_and_the_history_say(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    """The price stays up after the rate is corrected, so both keep the old one."""
    before = _site(plan)
    _link(plan, suppliers.says("main", 25, 9))
    url = reverse("admin:catalog_product_supplier_rate")
    answer = client.post(url, {"usdt_rate": "120000"}, follow=True)
    text = re.sub("[\u2068\u2069]|<[^>]+>", "", answer.content.decode())
    assert f"{plan.product.name}، {plan.title}: از {panel_toman(before)} به" in text
    assert f"به {panel_toman(3_500_000)}" in text
    review = reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])
    assert f'href="{review}"' in answer.content.decode()
    noted = LogEntry.objects.filter(object_id=str(plan.pk)).latest("pk")
    assert noted.user == operator and panel_toman(before) in noted.get_change_message()
    # The rate goes back and the price does not: no second note of a raise.
    count = LogEntry.objects.count()
    client.post(url, {"usdt_rate": "100000"}, follow=True)
    assert (_site(plan), LogEntry.objects.count()) == (3_500_000, count)


def test_an_offer_linked_by_mistake_says_what_the_price_was(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    """Taking the offer away again does not bring the price down."""
    dear = suppliers.says("dear", 60, 9)
    offers = reverse("admin:catalog_product_supplier_offers")
    listed = client.get(offers, {"plan": plan.pk, "q": "ChatGPT"}).content.decode()
    assert "با قیمت سایت" in listed and panel_toman(6_500_000) in listed
    url = reverse("admin:catalog_product_supplier_watch_link_create")
    sent = {"plan_id": plan.pk, "supplier_item_id": dear.pk, "offer_name": dear.name}
    answer = client.post(url, sent, follow=True).content.decode()
    link = plan.supplier_links.get()
    said = f"قیمت سایت از {panel_toman(3_000_000)} به {panel_toman(6_500_000)} رسید."
    assert said in answer
    noted = LogEntry.objects.filter(object_id=str(plan.pk)).latest("pk")
    assert panel_toman(3_000_000) in noted.get_change_message()
    away = reverse("admin:catalog_product_supplier_watch_link_remove", args=[link.pk])
    client.post(away, follow=True)
    assert _site(plan) == 6_500_000
    assert panel_toman(3_000_000) in client.get(_supply_page(plan)).content.decode()


def test_a_least_profit_ends_an_agreed_loss(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    Plan.objects.filter(pk=plan.pk).update(min_profit=None, sale_price=2_500_000)
    _link(plan, suppliers.says("main", 28, 9))
    _send(client, plan, confirm_loss="2500000")
    assert PlanWatchState.objects.get(plan=plan).accepted_cost == 2_800_000
    _send(client, plan, new_min_profit="100000")
    assert PlanWatchState.objects.get(plan=plan).accepted_cost is None
    assert (_site(plan), _state(plan)) == (2_900_000, supplier_watch.FROM_THE_FIRST)


def test_an_offer_shows_the_profit_the_site_would_make_with_it(plan: Plan) -> None:
    from apps.catalog.supplier_offers_admin import plan_margin

    at_rest = {"loss": 0, "own_price": 3_000_000}
    assert plan_margin(plan, 2_000_000) == {"margin": 1_000_000, **at_rest}
    # The price it takes for that is said beside it, since taking the offer away keeps it.
    assert plan_margin(plan, 2_800_000) == {"margin": 500_000, "raised_to": 3_300_000, **at_rest}
    # A discount that today's cost holds up: a lower rate, typed on the page, lets it down again.
    plan.sale_price, plan.promo_price = Decimal(5_000_000), Decimal(2_600_000)
    plan.cost_price = Decimal(2_300_000)
    assert plan_margin(plan, 2_300_000)["own_price"] == 2_600_000 < plan.effective_price


def test_the_database_refuses_a_negative_one(plan: Plan) -> None:
    plan.min_profit = Decimal(-1)
    with pytest.raises(ValidationError) as refused:
        plan.full_clean()
    assert "min_profit" in refused.value.message_dict
