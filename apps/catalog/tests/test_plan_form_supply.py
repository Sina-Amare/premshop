"""A plan with a supplier on its own form, in the lists, and before a customer.

The cost of such a plan is the supplier's, so the form shows it and never takes one back. What
a save does to the sale is said to whoever saved, and who the supplier is only to the owner.
"""

from __future__ import annotations

import re
from html import unescape
from typing import Any

import pytest
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import connection
from django.forms import modelform_factory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog import supplier_watch
from apps.catalog.admin import PlanForm
from apps.catalog.models import Plan, PlanWatchState, Product, SupplierSettings
from apps.catalog.tests.test_admin import change_url, form_of, operator, plan_prefix  # noqa: F401
from apps.catalog.tests.test_catalog_lists import cell, words
from apps.catalog.tests.test_catalog_way_back import helper  # noqa: F401
from apps.catalog.tests.test_plan_follows_supplier import (  # noqa: F401
    RATE,
    Suppliers,
    _link,
    plan,
    suppliers,
)
from apps.catalog.tests.test_supplier_watch import _make_plan
from apps.orders import services as order_services
from apps.orders.services import OrderLine

pytestmark = pytest.mark.django_db

PLANS = "admin:catalog_plan_changelist"


def plan_url(plan: Plan) -> str:  # noqa: F811
    return reverse("admin:catalog_plan_change", args=[plan.pk])


def supply_url(plan: Plan) -> str:  # noqa: F811
    return reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])


def both_forms(plan: Plan) -> list[tuple[str, str]]:  # noqa: F811
    """The two pages a plan is edited on, with the name of their form."""
    return [(change_url(plan.product), "product_form"), (plan_url(plan), "plan_form")]


def box(data: dict[str, Any], plan: Plan, name: str) -> str:  # noqa: F811
    """The posted name of one of the plan's fields, on either of its forms."""
    return name if name in data else f"{plan_prefix(data, plan)}-{name}"


def warnings_of(response: Any) -> list[str]:
    assert response.redirect_chain, response.context["errors"]
    return [
        unescape(str(message))
        for message in response.context["messages"]
        if message.level_tag == "warning"
    ]


def notes(body: str) -> list[str]:
    found = re.findall(r'<p class="supply-note">(.*?)</p>', body, re.S)
    return [unescape(re.sub(r"<[^>]+>", "", note)).strip() for note in found]


# --- The form ---------------------------------------------------------------------


def test_the_cost_of_a_linked_plan_is_shown_and_not_typed(
    client, operator, suppliers, plan  # noqa: F811
):
    _link(plan, suppliers.says("first", 6, 5))

    for url, form in both_forms(plan):
        body = client.get(url).content.decode()
        assert not [name for name in form_of(client, url, form) if name.endswith("cost_price")], url
        assert ">۱,۷۴۰,۰۰۰</output>" in body and "2088000" not in body, url
        label = re.search(r'<label class="([^"]*)" for="id_[^"]*cost_price"', body)
        assert label and "required" not in label[1].split(), "nothing is asked of the operator"
        cost_note, stock_note = notes(body)
        assert cost_note == "وقتی قیمت first عوض شود، این عدد هم خودکار به‌روز می‌شود."
        assert stock_note == "موجودی تأمین‌کننده: ۵ عدد"
        assert f'href="{supply_url(plan)}' in body


def test_other_staff_read_that_the_cost_follows_and_not_whom(
    client, helper, suppliers, plan  # noqa: F811
):
    _link(plan, suppliers.says("first", 6, 5))

    for url, _form in both_forms(plan):
        body = client.get(url).content.decode()
        assert ">۱,۷۴۰,۰۰۰</output>" in body
        assert notes(body)[0] == "وقتی قیمت تأمین‌کننده عوض شود، این عدد هم خودکار به‌روز می‌شود."
        assert "first" not in re.sub(r"<[^>]*>", " ", body), url
        assert supply_url(plan) not in body


def test_who_may_only_look_sees_no_cost(client, suppliers, plan):  # noqa: F811
    _link(plan, suppliers.says("first", 6, 5))
    viewer = User.objects.create_user("viewer@example.test", "x", is_staff=True)
    viewer.user_permissions.set(
        Permission.objects.filter(codename__in=["view_product", "view_plan"])
    )
    client.force_login(viewer)

    for url, _form in both_forms(plan):
        body = client.get(url).content.decode()
        assert "۳,۵۰۰,۰۰۰" in body, "positive control: the plan is on the page"
        assert "۱,۷۴۰,۰۰۰" not in body and "قیمت تأمین" not in words(body), url


@pytest.mark.parametrize("case", ["no supplier", "no rate"])
def test_a_cost_nobody_can_count_is_typed(client, operator, suppliers, plan, case):  # noqa: F811
    if case == "no rate":
        _link(plan, suppliers.says("first", 6, 5))
        SupplierSettings.objects.update(usdt_rate_toman=None)

    for cost, (url, form) in zip(("1900000", "1950000"), both_forms(plan), strict=True):
        data = form_of(client, url, form)
        data[box(data, plan, "cost_price")] = [cost]
        client.post(url, data, follow=True)
        plan.refresh_from_db()
        assert plan.cost_price == int(cost), url


@pytest.mark.parametrize("page", [0, 1])
def test_a_page_opened_before_the_link_cannot_write_its_old_cost(
    client, operator, suppliers, plan, page  # noqa: F811
):
    url, form = both_forms(plan)[page]
    stale = form_of(client, url, form)
    stale[box(stale, plan, "cost_price")] = ["2099000"]
    stale[box(stale, plan, "sale_price")] = ["3600000"]
    _link(plan, suppliers.says("first", 6, 5))

    response = client.post(url, stale, follow=True)

    assert response.redirect_chain
    plan.refresh_from_db()
    assert (plan.sale_price, plan.cost_price, plan.supplier_stock) == (3_600_000, 1_740_000, 5)


@pytest.mark.parametrize("page", [0, 1])
def test_a_page_opened_while_linked_still_saves_after_the_link_is_gone(
    client, operator, suppliers, plan, page  # noqa: F811
):
    """Its cost box was not on that page, so a required field nobody was shown cannot refuse it."""
    [link] = _link(plan, suppliers.says("first", 6, 5))
    url, form = both_forms(plan)[page]
    stale = form_of(client, url, form)
    stale[box(stale, plan, "sale_price")] = ["3600000"]
    supplier_watch.remove_plan_link(link.pk)

    response = client.post(url, stale, follow=True)

    assert response.redirect_chain
    plan.refresh_from_db()
    assert (plan.sale_price, plan.cost_price) == (3_600_000, 1_740_000)


def test_a_cost_that_moves_while_the_form_is_saved_refuses_nothing(
    client, operator, suppliers, plan  # noqa: F811
):
    """Two refreshes, one before the row was read and one after. The operator has no box to
    answer in, so «changed meanwhile» would leave the save with no way on."""
    _link(plan, suppliers.says("first", 6, 5))
    url, form = both_forms(plan)[1]
    mark = form_of(client, url, form)["stock_version"][0]
    form_class = modelform_factory(Plan, form=PlanForm, fields=("cost_price", "stock_quantity"))
    suppliers.says("first", 7, 5)
    bound = form_class(
        {"stock_version": mark, "stock_quantity": ""}, instance=Plan.objects.get(pk=plan.pk)
    )
    suppliers.says("first", 8, 5)

    assert bound.is_valid(), bound.errors
    assert bound.cleaned_data["cost_price"] == 8 * RATE


# --- What a save says -------------------------------------------------------------


@pytest.mark.parametrize("page", [0, 1])
def test_a_price_under_the_cost_stops_the_sale_and_says_so(
    client, operator, suppliers, plan, page  # noqa: F811
):
    _link(plan, suppliers.says("first", 6, 5))
    url, form = both_forms(plan)[page]

    data = form_of(client, url, form)
    assert warnings_of(client.post(url, data, follow=True)) == [], "nothing to say when all is well"
    data = form_of(client, url, form)
    data[box(data, plan, "sale_price")] = ["1500000"]
    [warning] = warnings_of(client.post(url, data, follow=True))

    plan.refresh_from_db()
    assert not plan.is_in_stock
    assert plan.title in warning and supply_url(plan) in warning
    assert "متوقف" in warning and "ضرر" in warning
    # A plan that stands stopped is named at every save, until its price or a supplier is.
    [again] = warnings_of(client.post(url, form_of(client, url, form), follow=True))
    assert again == warning
    data = form_of(client, url, form)
    data[box(data, plan, "sale_price")] = ["3500000"]
    assert warnings_of(client.post(url, data, follow=True)) == []
    plan.refresh_from_db()
    assert plan.is_in_stock


@pytest.mark.parametrize("page", [0, 1])
def test_an_agreed_loss_holds_until_the_price_is_another(
    client, operator, suppliers, plan, page  # noqa: F811
):
    _link(plan, suppliers.says("first", 6, 5))
    Plan.objects.filter(pk=plan.pk).update(sale_price=1_500_000)
    PlanWatchState.objects.filter(plan=plan).update(accepted_cost=1_740_000)
    url, form = both_forms(plan)[page]

    data = form_of(client, url, form)
    data[box(data, plan, "max_quantity")] = ["2"]
    assert warnings_of(client.post(url, data, follow=True)) == []
    plan.refresh_from_db()
    assert plan.is_in_stock and plan.max_quantity == 2

    data = form_of(client, url, form)
    data[box(data, plan, "sale_price")] = ["1400000"]
    [warning] = warnings_of(client.post(url, data, follow=True))
    assert "ضرر" in warning
    plan.refresh_from_db()
    assert not plan.is_in_stock


def test_a_plan_nobody_has_is_named_by_its_product(client, operator, suppliers, plan):  # noqa: F811
    _link(plan, suppliers.says("first", 6, 0))
    url = change_url(plan.product)

    [warning] = warnings_of(client.post(url, form_of(client, url), follow=True))

    assert "هیچ تأمین‌کننده‌ای" in warning and supply_url(plan) in warning


def test_another_length_makes_a_link_wait_and_the_save_says_so(
    client, operator, suppliers, plan  # noqa: F811
):
    _link(plan, suppliers.says("first", 6, 5, duration_days=30))
    url = change_url(plan.product)
    data = form_of(client, url)
    data[box(data, plan, "duration_days")] = ["90"]

    [warning] = warnings_of(client.post(url, data, follow=True))

    assert supply_url(plan) in warning
    state = PlanWatchState.objects.get(plan=plan)
    assert state.supply_state != supplier_watch.FROM_THE_FIRST


@pytest.mark.parametrize(("price", "stock"), [("1500000", 5), ("3500000", 0)])
def test_other_staff_hear_what_stopped_without_the_supplier(
    client, helper, suppliers, plan, price, stock  # noqa: F811
):
    _link(plan, suppliers.says("first", 6, stock))
    url, form = both_forms(plan)[1]
    data = form_of(client, url, form)
    data["sale_price"] = [price]

    [warning] = warnings_of(client.post(url, data, follow=True))

    assert plan.title in warning and "first" not in warning and supply_url(plan) not in warning
    assert ("۱,۷۴۰,۰۰۰" in warning) == (stock > 0), warning


@pytest.mark.parametrize("right", ["change_product", "add_plan"])
def test_who_may_not_change_plans_hears_that_a_sale_stopped_and_not_the_cost(
    client, suppliers, plan, right  # noqa: F811
):
    """A product's text is saved by people who read its plans' cost nowhere else. Who may add a
    plan typed that cost, so they are told it."""
    _link(plan, suppliers.says("first", 6, 5))
    Plan.objects.filter(pk=plan.pk).update(sale_price=1_500_000)
    writer = User.objects.create_user("writer@example.test", "x", is_staff=True)
    writer.user_permissions.set(
        Permission.objects.filter(codename__in=["view_product", "change_product", right])
    )
    client.force_login(writer)
    url = change_url(plan.product)

    [warning] = warnings_of(client.post(url, form_of(client, url), follow=True))

    assert plan.title in warning and "متوقف" in warning
    assert ("۱,۷۴۰,۰۰۰" in warning) is ("قیمت" in warning) is (right == "add_plan"), warning


def test_a_plan_without_a_supplier_keeps_the_warning_about_its_own_cost(
    client, operator, plan  # noqa: F811
):
    url, form = both_forms(plan)[1]
    data = form_of(client, url, form)
    data["sale_price"] = ["1500000"]

    [warning] = warnings_of(client.post(url, data, follow=True))

    assert "زیر قیمت تأمین" in warning


# --- The lists --------------------------------------------------------------------


def test_the_list_finds_and_names_a_plan_its_suppliers_do_not_have(
    client, operator, suppliers  # noqa: F811
):
    well, empty, dear = (_make_plan(slug=slug) for slug in ("well", "empty", "dear"))
    Product.objects.filter(pk=empty.product_id).update(name="Empty")
    Product.objects.filter(pk=dear.product_id).update(name="Dear")
    _link(well, suppliers.says("first", 6, 5))
    _link(empty, suppliers.says("second", 6, 0))
    _link(dear, suppliers.says("third", 60, 5))

    def shown(**asked: str) -> tuple[set[int], str]:
        response = client.get(reverse(PLANS), asked)
        assert response.status_code == 200
        return {row.pk for row in response.context["cl"].result_list}, response.content.decode()

    assert shown(sale="open")[0] == {well.pk}
    found, body = shown(sale="unsupplied")
    assert found == {empty.pk, dear.pk}
    said = {name: words(cell(body, "sale_state", name)) for name in ("Empty", "Dear")}
    assert said["Empty"] == str(supplier_watch.NOBODY_HAS_IT.label)
    assert said["Dear"] == str(supplier_watch.FOR_LOSS.label)
    # Said in the column of the sale, and not a second time beside the supplier's name.
    assert words(cell(body, "supply_source", "Dear")) == "third"


def test_other_staff_read_one_neutral_word_for_both(client, helper, suppliers):  # noqa: F811
    empty, dear = _make_plan(slug="empty"), _make_plan(slug="dear")
    _link(empty, suppliers.says("second", 6, 0))
    _link(dear, suppliers.says("third", 60, 5))

    body = client.get(reverse(PLANS)).content.decode()

    said = re.findall(r'<td class="[^"]*field-sale_state[^>]*>(.*?)</td>', body, re.S)
    assert [words(pill) for pill in said] == ["فعلاً تأمین نمی‌شود"] * 2
    assert str(supplier_watch.NOBODY_HAS_IT.label) not in body
    assert str(supplier_watch.FOR_LOSS.label) not in body


def test_the_stock_column_is_in_the_order_of_what_can_be_sold(
    client, operator, suppliers  # noqa: F811
):
    few, some, many = (_make_plan(slug=slug) for slug in ("few", "some", "many"))
    _link(few, suppliers.says("first", 6, 2))
    Plan.objects.filter(pk=few.pk).update(stock_quantity=90)
    Plan.objects.filter(pk=some.pk).update(stock_quantity=4)
    _link(many, suppliers.says("second", 6, 9))
    page = client.get(reverse(PLANS))
    column = page.context["cl"].list_display.index("stock")

    rows = client.get(reverse(PLANS), {"o": str(column)}).context["cl"].result_list

    assert [row.pk for row in rows] == [few.pk, some.pk, many.pk]


@pytest.mark.parametrize("owner", [True, False])
@pytest.mark.parametrize("page", ["admin:catalog_plan_changelist", "product"])
def test_more_linked_plans_cost_no_more_queries(
    client, suppliers, request, owner, page  # noqa: F811
):
    request.getfixturevalue("operator" if owner else "helper")
    first = _make_plan(slug="first")
    offers = [suppliers.says(f"shop-{n}", 6 + n, 0 if n % 2 else 5) for n in range(6)]
    _link(first, offers[0])
    url = change_url(first.product) if page == "product" else reverse(page)

    def cost() -> int:
        with CaptureQueriesContext(
            connection,
        ) as queries:
            assert client.get(url).status_code == 200
        assert not [q for q in queries if '"catalog_suppliersnapshot"."items"' in q["sql"]]
        return len(queries)

    client.get(url)
    before = cost()
    for n, offer in enumerate(offers[1:]):
        more = Plan.objects.create(
            product=first.product,
            title=f"پلن {n}",
            duration_days=30,
            cost_price=1,
            sale_price=3_500_000,
            input_type="none",
            telegram_required=False,
        )
        _link(more, offer)
    assert cost() == before


# --- The customer -----------------------------------------------------------------


def test_a_customer_cannot_choose_a_plan_nobody_has(client, suppliers, plan):  # noqa: F811
    """The shop's own «ناموجود», on the product page and in the quick choice, and nothing more."""
    product = plan.product
    other = Plan.objects.create(
        product=product,
        title="۳ ماهه",
        duration_days=90,
        cost_price=1,
        sale_price=9_000_000,
        input_type="none",
        telegram_required=False,
    )
    _link(plan, suppliers.says("first", 6, 0))

    page = client.get(reverse("product", args=[product.slug])).content.decode()
    choices = dict(re.findall(r'<input type="radio" name="plan" value="(\d+)"([^>]*)>', page))
    assert "disabled" in choices[str(plan.pk)] and "checked" in choices[str(other.pk)]
    assert "فعلاً ناموجود" in page
    quick = client.get(reverse("category", args=[product.category.slug])).content.decode()
    assert f"?plan={other.pk}" in quick, "positive control: the quick choice is on the page"
    assert f"?plan={plan.pk}" not in quick
    assert quick.count('class="quick-plans__unavailable">فعلاً ناموجود') == 1
    assert "خرید از تأمین‌کننده" not in page + quick


@pytest.mark.parametrize("left", [0, 1])
def test_a_cart_with_more_than_the_supplier_has_stays_and_cannot_be_ordered(
    client, suppliers, plan, left  # noqa: F811
):
    Plan.objects.filter(pk=plan.pk).update(max_quantity=3)
    _link(plan, suppliers.says("first", 6, 5))
    buyer = User.objects.create_user("buyer@example.test", "x", phone="+989120000001")
    client.force_login(buyer)
    client.post("/cart/add/", {"plan": plan.pk, "quantity": 2})
    assert client.get("/cart/").context["cart"].ready

    suppliers.says("first", 6, left)

    response = client.get("/cart/")
    [line] = response.context["cart"].lines
    assert line.quantity == 2 and not response.context["cart"].ready
    assert line.unavailable == (left == 0) and line.quantity_invalid
    body = response.content.decode()
    said = '<p class="cart-line__stock">ناموجود' if left == 0 else "تعداد را کم کنید."
    assert said in body
    assert "تأمین‌کننده" not in body
    checkout = client.get("/checkout/").content.decode()
    assert "سبد خرید را بررسی کنید" in checkout and 'value="checkout"' not in checkout
    with pytest.raises(
        ValidationError, match="فعلاً موجود نیست" if left == 0 else "بیشتر از موجودی"
    ):
        order_services.place_order(
            user=buyer,
            lines=[OrderLine(plan=Plan.objects.get(pk=plan.pk), quantity=2)],
            email="buyer@gmail.com",
        )
