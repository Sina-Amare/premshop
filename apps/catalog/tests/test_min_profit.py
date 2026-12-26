"""A plan's least profit: the site's price goes up with the supplier's, by as much as it must."""

# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog import pricing, supplier_feed, supplier_watch
from apps.catalog.models import Plan, PlanWatchState, SupplierAlert
from apps.catalog.tests.test_admin import catalogue, operator  # noqa: F401
from apps.catalog.tests.test_plan_follows_supplier import (  # noqa: F401
    Suppliers,
    _link,
    _now,
    _state,
    order,
    suppliers,
)
from apps.catalog.tests.test_plan_form_supply import both_forms, box, form_of, warnings_of
from apps.catalog.tests.test_supplier_watch import _make_plan
from apps.core.admin_site import PASSWORD_BACKEND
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
    assert "قیمت سایت بالا رفت" in alert.title
    assert "قیمت سایت از ۳,۰۰۰,۰۰۰ تومان به ۳,۰۱۰,۰۰۰ تومان رسید." in alert.body_html
    assert "سود هر فروش: ۵۰۰,۰۰۰ تومان" in alert.body_html

    suppliers.says("main", 28, 9)
    assert told.count() == 2 and not told.latest("pk").silent, "a big one rings"
    suppliers.says("main", 28, 0)
    assert told.count() == 3, "the change of supplier tells of its raise itself"
    assert "به ۳,۴۰۰,۰۰۰ تومان رسید." in told.latest("pk").body_html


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
    for html in (page, cart):
        assert "۲,۸۰۰,۰۰۰" not in html and "۵۰۰,۰۰۰ تومان" not in html, "cost and profit are ours"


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


def test_a_new_rate_says_how_many_prices_it_raised(
    client: Client, operator: User, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 25, 9))
    url = reverse("admin:catalog_product_supplier_rate")
    answer = client.post(url, {"usdt_rate": "120000"}, follow=True)
    assert _site(plan) == 3_500_000
    assert "قیمت فروش ۱ پلن بالا رفت" in answer.content.decode()
    assert not SupplierAlert.objects.filter(plan=plan).exists(), "said on the page instead"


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

    assert plan_margin(plan, 2_000_000) == {"margin": 1_000_000, "loss": 0}
    assert plan_margin(plan, 2_800_000) == {"margin": 500_000, "loss": 0}


def test_the_database_refuses_a_negative_one(plan: Plan) -> None:
    plan.min_profit = Decimal(-1)
    with pytest.raises(ValidationError) as refused:
        plan.full_clean()
    assert "min_profit" in refused.value.message_dict
