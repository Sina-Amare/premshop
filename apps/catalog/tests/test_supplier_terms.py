"""What a plan promises while it is bought from one supplier, and once the shop goes to another."""

# ruff: noqa: F811

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.catalog import supplier_watch, transfer
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    PlanWatchState,
    Product,
    SupplierItem,
)
from apps.catalog.tests.test_plan_follows_supplier import Suppliers, _link, suppliers  # noqa: F401
from apps.catalog.tests.test_supplier_watch import _make_plan
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.models import OrderItem
from apps.orders.panel_steps import order_url
from apps.orders.services import OrderLine, place_order
from apps.payments.services import record_manual_payment

pytestmark = pytest.mark.django_db

SHORT: dict[str, Any] = {
    "warranty": "days_3",
    "delivery_hours": 5,
    "refund_note": "فقط تعویض دارد.",
    "delivery_template": "از ربات دوم بخرید.",
}


@pytest.fixture
def owner() -> User:
    return User.objects.create_superuser(email="owner-terms@example.test")


@pytest.fixture
def two(suppliers: Suppliers, owner: User) -> tuple[Plan, PlanSupplierLink, PlanSupplierLink]:
    """A plan of 28 days from two suppliers, and the second gives 3."""
    plan = _make_plan(slug="two-suppliers")
    first, second = _link(plan, suppliers.says("first", 10, 5), suppliers.says("second", 11, 5))
    say(second, SHORT, owner)
    return fresh(plan), first, second


def say(link: PlanSupplierLink, terms: dict[str, Any], user: Any = None) -> None:
    link.refresh_from_db()
    supplier_watch.set_link_terms(link.pk, terms, seen=supplier_watch.terms_mark(link), user=user)


def fresh(plan: Plan) -> Plan:
    return Plan.objects.select_related("product").get(pk=plan.pk)


def page_of(client: Client, plan: Plan) -> str:
    return client.get(plan.product.get_absolute_url()).content.decode()


def sent(link: PlanSupplierLink, **boxes: Any) -> dict[str, Any]:
    link.refresh_from_db()
    prefix = f"terms-{link.pk}-"
    return {prefix + name: value for name, value in boxes.items()} | {
        "terms_mark": supplier_watch.terms_mark(link)
    }


def terms_url(link: PlanSupplierLink) -> str:
    return reverse("admin:catalog_product_supplier_watch_link_terms", args=[link.pk])


def supply_url(plan: Plan) -> str:
    return reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])


def test_the_page_says_the_terms_of_the_supplier_in_use_and_the_firsts_again_when_it_is_back(
    client: Client, suppliers: Suppliers, two: tuple[Plan, PlanSupplierLink, PlanSupplierLink]
) -> None:
    plan, first, second = two
    assert "تا ۲۸ روز پس از تحویل" in page_of(client, plan)
    assert plan.supplier_terms == {}

    suppliers.says("first", 10, 0)
    body = page_of(client, plan)
    assert PlanWatchState.objects.get(plan=plan).current_link_id == second.pk
    assert "تا ۳ روز پس از تحویل" in body and "۲۸ روز" not in body
    assert "تحویل تا ۵ ساعت" in body and "فقط تعویض دارد." in body
    assert "از ربات دوم بخرید." not in body, "the operator's note is not the customer's"
    assert fresh(plan).terms.delivery_template == "از ربات دوم بخرید."

    suppliers.says("first", 10, 4)
    body = page_of(client, plan)
    assert PlanWatchState.objects.get(plan=plan).current_link_id == first.pk
    assert "تا ۲۸ روز پس از تحویل" in body and "تا ۳ روز" not in body
    assert "فقط تعویض دارد." not in body


def test_an_order_keeps_the_terms_it_was_sold_with(
    client: Client,
    suppliers: Suppliers,
    two: tuple[Plan, PlanSupplierLink, PlanSupplierLink],
) -> None:
    plan = two[0]
    buyers = [User.objects.create_user(phone=f"+98912000008{n}") for n in range(2)]

    def bought_by(buyer: User) -> OrderItem:
        lines = [OrderLine(plan, 1)]
        return place_order(user=buyer, lines=lines, email="buyer@gmail.com").items.get()

    before = bought_by(buyers[0])
    suppliers.says("first", 10, 0)
    client.post(reverse("cart-add"), {"plan": plan.pk, "quantity": 1})
    assert "تحویل تا ۵ ساعت" in client.get(reverse("cart")).content.decode()
    after = bought_by(buyers[1])
    before.refresh_from_db()
    assert before.product_snapshot["warranty"] == "days_28"
    assert after.product_snapshot["warranty"] == "days_3"
    assert after.product_snapshot["delivery_hours"] == 5
    assert after.product_snapshot["refund_note"] == "فقط تعویض دارد."


def test_the_delivery_note_is_that_of_the_supplier_to_buy_this_order_from(
    client: Client,
    owner: User,
    suppliers: Suppliers,
    two: tuple[Plan, PlanSupplierLink, PlanSupplierLink],
) -> None:
    """The last unit of the first is there for this order, while the next is sold from the second."""
    plan, first, second = two
    say(first, {"delivery_template": "از ربات اول بخرید."})
    suppliers.says("first", 10, 1)
    buyer = User.objects.create_user(phone="+989120000085")
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)], email="buyer@gmail.com")
    record_manual_payment(
        order_id=order.pk,
        actor=owner,
        amount=order.total_amount,
        bank_ref="terms-1",
    )
    suppliers.read("second")
    assert PlanWatchState.objects.get(plan=plan).current_link_id == second.pk
    url = order_url(order.pk, "", item=order.items.get().pk)
    helper = User.objects.create_user(phone="+989120000086", is_staff=True)
    helper.user_permissions.set(Permission.objects.filter(content_type__app_label="orders"))
    for reader in (owner, helper):
        client.force_login(reader, backend=PASSWORD_BACKEND)
        body = client.get(url).content.decode()
        assert "از ربات اول بخرید." in body and "از ربات دوم بخرید." not in body


def test_a_text_that_does_not_apply_is_not_kept_with_the_order(
    client: Client, two: tuple[Plan, PlanSupplierLink, PlanSupplierLink]
) -> None:
    plan, first, _second = two
    say(first, {"usage_notes": "موضوعیت ندارد"})
    buyer = User.objects.create_user(phone="+989120000087")
    lines = [OrderLine(fresh(plan), 1)]
    order = place_order(user=buyer, lines=lines, email="buyer@gmail.com")
    assert order.items.get().product_snapshot["usage_notes"] == ""


def test_terms_saved_while_a_loss_cannot_be_counted_reach_the_page(
    client: Client,
    suppliers: Suppliers,
    two: tuple[Plan, PlanSupplierLink, PlanSupplierLink],
) -> None:
    plan, first, second = two
    supplier_watch.remove_plan_link(second.pk)
    suppliers.says("first", 100, 5)
    SupplierItem.objects.filter(pk=first.supplier_item_id).update(usd_equivalent_price=None)
    say(first, {"warranty": "days_9"})
    assert PlanWatchState.objects.get(plan=plan).supply_state == supplier_watch.STOPPED_FOR_LOSS
    assert "تا ۹ روز پس از تحویل" in page_of(client, plan)


def test_an_empty_term_is_the_plans_and_a_supplier_may_take_a_text_away(
    suppliers: Suppliers, two: tuple[Plan, PlanSupplierLink, PlanSupplierLink]
) -> None:
    plan, first, _second = two
    Plan.objects.filter(pk=plan.pk).update(
        warranty="days_25", delivery_note="همان روز", usage_notes="- یک دستگاه"
    )
    say(first, {"refund_note": "موضوعیت ندارد"})
    terms = fresh(plan).terms
    assert (terms.warranty, terms.delivery_note, terms.refund_note) == ("days_25", "همان روز", "")
    say(first, {"delivery_hours": 2})
    terms = fresh(plan).terms
    assert terms.delivery_sentence == "تحویل تا ۲ ساعت", "the plan's sentence was for other hours"
    assert terms.usage_notes == "- یک دستگاه"
    say(first, {"delivery_hours": 2, "delivery_note": "تا دو ساعت بعد"})
    assert fresh(plan).terms.delivery_sentence == "تا دو ساعت بعد"
    # It ends with the subscription of 30 days.
    say(first, {"warranty": "days_90"})
    assert fresh(plan).terms.warranty == Product.Warranty.FULL_PERIOD


def test_the_last_suppliers_terms_stay_until_another_is_known_and_go_with_its_link(
    client: Client,
    owner: User,
    suppliers: Suppliers,
    two: tuple[Plan, PlanSupplierLink, PlanSupplierLink],
) -> None:
    plan, first, second = two
    suppliers.says("first", 10, 0)
    # Each offer becomes that of another length, so neither fits the plan.
    for key in ("first", "second"):
        suppliers.says(key, 11, 5, name="ChatGPT Plus 12 months")
    assert PlanWatchState.objects.get(plan=plan).current_link_id is None
    assert fresh(plan).supplier_terms == SHORT, "what is sold on is sold as before"
    client.force_login(owner, backend=PASSWORD_BACKEND)
    for boxes, warranty in (({}, "days_28"), ({"warranty": "none"}, "days_28")):
        # Emptied, it is the plan's again at once, and nothing says this one was the last.
        body = client.post(terms_url(second), sent(second, **boxes), follow=True).content.decode()
        assert ("مشتری از همین حالا آن را می‌بیند" in body) is (not boxes)
        assert fresh(plan).terms.warranty == warranty
    Plan.objects.filter(pk=plan.pk).update(supplier_terms={"warranty": "none"})
    say(second, {"warranty": "days_7"})
    assert fresh(plan).terms.warranty == "days_7"
    supplier_watch.remove_plan_link(second.pk)
    assert fresh(plan).supplier_terms == {}

    say(first, {"warranty": "days_14"})
    suppliers.says("first", 10, 3)
    assert fresh(plan).terms.warranty == "days_14"
    supplier_watch.remove_plan_link(first.pk)
    assert fresh(plan).supplier_terms == {} and fresh(plan).terms.warranty == "days_28"


def test_a_switch_asks_for_no_new_word_and_each_offer_is_held_to_its_own_terms(
    suppliers: Suppliers, two: tuple[Plan, PlanSupplierLink, PlanSupplierLink]
) -> None:
    plan, _first, second = two

    def states() -> list[tuple[str, bool]]:
        supply = supplier_watch.supply_now(fresh(plan))
        assert supply is not None
        return [(supplier_watch.link_state(ev).key, ev.usable) for ev in supply.link_evals]

    before = states()
    assert all(usable for _key, usable in before)
    suppliers.says("first", 10, 0)
    suppliers.says("first", 10, 5)
    assert states() == before
    item = second.supplier_item
    item.warranty_bucket, item.warranty_min_days = "short", 3
    second.refresh_from_db()
    second.supplier_item = item
    codes = [code for code, _ in supplier_watch.compare_plan_and_offer(second, plan).warnings]
    assert "warranty_shorter" not in codes, "3 days are promised, and 3 are given"
    second.terms = {}
    codes = [code for code, _ in supplier_watch.compare_plan_and_offer(second, plan).warnings]
    assert "warranty_shorter" in codes


def test_the_owner_fills_them_in_on_the_plans_supply_page(
    client: Client, owner: User, two: tuple[Plan, PlanSupplierLink, PlanSupplierLink]
) -> None:
    plan, first, second = two
    client.force_login(owner, backend=PASSWORD_BACKEND)
    body = client.get(supply_url(plan)).content.decode()
    assert "گارانتی و شرایط این تأمین‌کننده" in body and "مثل پلن (تا ۲۸ روز پس از تحویل)" in body
    boxes = {"warranty": "days", "warranty_days": "۲۵", "delivery_hours": "۱۲", "refund_note": ""}
    answer = client.post(terms_url(first), sent(first, **boxes), follow=True)
    first.refresh_from_db()
    assert first.terms == {"warranty": "days_25", "delivery_hours": 12}
    assert "مشتری از همین حالا آن را می‌بیند" in answer.content.decode()
    assert "شرایط تأمین‌کننده‌ی ۱: گارانتی، مهلت تحویل (ساعت)" in answer.content.decode()
    assert fresh(plan).terms.warranty == "days_25"
    # The plan's form says whose terms the customer sees.
    form = client.get(reverse("admin:catalog_plan_change", args=[plan.pk])).content.decode()
    assert form.count("مشتری شرایط او را به‌جای این می‌بیند") == 3, "and of the time's sentence"

    twice = sent(first, warranty="none", delivery_template="از ربات اول")
    for _ in range(2):
        body = client.post(terms_url(first), twice, follow=True).content.decode()
        assert "ذخیره شد" in body and "در همین فاصله عوض شده بود" not in body
    assert "شرایط تأمین‌کننده‌ی ۱: گارانتی، مهلت تحویل (ساعت)، یادداشت تحویل" in body

    stale = sent(second, warranty="none")
    say(second, {"warranty": "days_9"})
    answer = client.post(terms_url(second), stale, follow=True)
    assert "در همین فاصله عوض شده بود" in answer.content.decode()
    second.refresh_from_db()
    assert second.terms == {"warranty": "days_9"}
    # A refused page keeps the mark it was opened with, so its next save says so too.
    late = sent(second, warranty="days", warranty_days="0")
    say(second, {"warranty": "days_8"})
    body = client.post(terms_url(second), late).content.decode()
    assert f'name="terms_mark" value="{late["terms_mark"]}"' in body
    client.post(terms_url(second), sent(second))
    second.refresh_from_db()
    assert second.terms == {}, "every box emptied is the plan again"


@pytest.mark.parametrize(
    ("boxes", "said"),
    [
        ({"warranty": "days", "warranty_days": "0"}, ""),
        ({"warranty": "days", "warranty_days": "7 تا 10"}, ""),
        ({"delivery_hours": "49"}, "۴۸"),
        ({"refund_note": "ا" * 301}, "300"),
        ({"important_note": "[تصمیم مالک: مهلت]"}, "جای خالی"),
    ],
)
def test_what_cannot_be_promised_is_refused_beside_its_box_and_nothing_is_lost(
    client: Client,
    owner: User,
    two: tuple[Plan, PlanSupplierLink, PlanSupplierLink],
    boxes: dict[str, str],
    said: str,
) -> None:
    plan, first, _second = two
    client.force_login(owner, backend=PASSWORD_BACKEND)
    answer = client.post(terms_url(first), sent(first, usage_notes="- نوشته‌ی من", **boxes))
    body = answer.content.decode()
    assert answer.status_code == 400
    assert body.count("data-focus-on-load") == 1 and "- نوشته‌ی من" in body
    assert said in body
    first.refresh_from_db()
    assert first.terms == {} and fresh(plan).supplier_terms == {}


def test_only_the_owner_sets_them(
    client: Client, two: tuple[Plan, PlanSupplierLink, PlanSupplierLink]
) -> None:
    _plan, first, _second = two
    staff = User.objects.create_user(phone="+989120000079", is_staff=True)
    staff.user_permissions.set(Permission.objects.filter(content_type__app_label="catalog"))
    client.force_login(staff)
    assert client.post(terms_url(first), sent(first, warranty="none")).status_code == 403
    first.refresh_from_db()
    assert first.terms == {}


def test_the_catalogues_file_holds_the_plans_terms_and_not_a_suppliers(
    suppliers: Suppliers, two: tuple[Plan, PlanSupplierLink, PlanSupplierLink]
) -> None:
    plan = two[0]
    suppliers.says("first", 10, 0)
    assert fresh(plan).supplier_terms == SHORT
    told = str(transfer.product_content(plan.product))
    assert "days_3" not in told and "فقط تعویض دارد." not in told


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [390, 1440])
def test_the_terms_are_typed_and_saved_in_a_browser(
    client: Client,
    owner: User,
    browser: Any,
    live_server: Any,
    two: tuple[Plan, PlanSupplierLink, PlanSupplierLink],
    width: int,
) -> None:
    plan, first, _second = two
    client.force_login(owner, backend=PASSWORD_BACKEND)
    context = browser.new_context(
        base_url=live_server.url, viewport={"width": width, "height": 900}
    )
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    page.goto(supply_url(plan))
    card = page.locator(f"#link-{first.pk}")
    card.get_by_text("گارانتی و شرایط این تأمین‌کننده").click()
    days = card.get_by_label("تعداد روز گارانتی")
    expect(days).to_be_hidden()
    card.get_by_label("گارانتی", exact=True).select_option("days")
    expect(days).to_be_visible()
    days.fill("۲۱")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    card.get_by_role("button", name="ذخیره‌ی شرایط").click()
    expect(page.get_by_text("مشتری از همین حالا آن را می‌بیند")).to_be_visible()
    page.goto(plan.product.get_absolute_url())
    expect(page.get_by_text("تا ۲۱ روز پس از تحویل").first).to_be_visible()
    context.close()
