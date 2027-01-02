"""The order pages offer a staff account only the actions its permissions let it finish."""

import re
from datetime import timedelta

import pytest
import time_machine
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Product
from apps.core.formatting import panel_toman
from apps.orders import services
from apps.orders.tests.test_delivery import deliver, queued, staff_with
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.orders.tests.test_replacement import claim
from apps.payments.models import Refund

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("state", ["queued", "delivered"])
def test_view_only_staff_get_no_form_that_needs_change_rights(client, buyer, plan, operator, state):
    order, item = queued(buyer, plan, operator)
    if state == "delivered":
        deliver(item, operator)
    change = reverse("admin:orders_order_change", args=[order.pk])
    claimed = reverse("admin:orders_order_item_action", args=[order.pk, item.pk, "claim"])
    action = (
        claimed
        if state == "delivered"
        else reverse("admin:orders_order_deliver", args=[order.pk, item.pk])
    )
    reveal = reverse("admin:orders_order_reveal_delivery", args=[order.pk, item.pk])
    client.force_login(operator)
    assert f'action="{action}"' in client.get(change).content.decode()

    client.force_login(staff_with("view_order", "view_orderitem"))
    response = client.get(change)

    assert response.status_code == 200
    body = response.content.decode().split('<section class="order-now"', 1)[1]
    assert action not in body
    # Reading a delivery is a view right, so its button stays. It is the only thing to send,
    # beside the check of a support identifier, which changes nothing.
    assert (reveal in body) == (state == "delivered")
    match = reverse("admin:orders_order_support_match", args=[order.pk])
    assert set(re.findall(r'action="([^"]+)"', body)) <= {reveal, match}
    assert client.post(action, {"expected_event_id": "1"}).status_code == 403


def test_a_customer_kept_by_orders_is_shown_the_orders_that_keep_them(client, buyer, plan):
    order = services.place_order(user=buyer, lines=[services.OrderLine(plan, 1)])
    staff = staff_with("view_user", "delete_user", "view_order")
    client.force_login(staff)

    body = client.post(
        reverse("admin:accounts_user_changelist"),
        {"action": "delete_selected", "_selected_action": [buyer.pk]},
    ).content.decode()

    assert str(order) in body
    assert "<li>سفارش</li>" not in body
    assert "در صفحه‌ی هر کاربر" in body and "همین کاربر" not in body


@pytest.mark.parametrize("sees_orders", [False, True])
def test_the_delete_page_of_a_sold_plan_names_its_orders_only_to_who_may_see_them(
    client, buyer, plan, sees_orders
):
    order = services.place_order(user=buyer, lines=[services.OrderLine(plan, 1)])
    rights = ["view_product", "delete_product", "view_plan", "delete_plan"]
    client.force_login(staff_with(*rights, *(["view_order"] if sees_orders else [])))
    pages = [
        client.get(reverse("admin:catalog_product_delete", args=[plan.product_id])),
        client.get(reverse("admin:catalog_plan_delete", args=[plan.pk])),
        client.post(
            reverse("admin:catalog_plan_changelist"),
            {"action": "delete_selected", "_selected_action": [plan.pk]},
        ),
    ]
    several = pages.pop().content.decode()
    for page in pages:
        body = page.content.decode()
        assert (str(order) in body) is sees_orders
        assert "<li>محصول سفارش" in body, "that it was sold is said to everyone"
    # Of several at once the page names the ones that stay, and no order.
    assert str(plan) in several and str(order) not in several


@pytest.mark.parametrize("sees_items", [False, True])
def test_every_account_that_opens_an_order_sees_what_it_contains(
    client, buyer, plan, operator, sees_items
):
    order, item = queued(buyer, plan, operator)
    codenames = ["view_order", "change_order", "view_payment"]
    client.force_login(staff_with(*codenames, *(["view_orderitem"] if sees_items else [])))
    body = client.get(reverse("admin:orders_order_change", args=[order.pk])).content.decode()
    assert item.product_snapshot["name"] in body
    if not sees_items:
        products = body.split('id="order-products-title"', 1)[1].split("</section>", 1)[0]
        assert item.product_snapshot["name"] in products
        assert "در صف تحویل" in products
        # Names and states, as the list says to the same account: no price, reveal or control.
        assert "<form" not in products and "href" not in products and "تومان" not in products


def test_the_cost_of_a_product_is_shown_only_to_who_delivers_it(client, buyer, plan, operator):
    order, item = queued(buyer, plan, operator)
    item.cost_snapshot = 3141592
    item.save(update_fields=["cost_snapshot"])
    page = reverse("admin:orders_order_change", args=[order.pk])
    seeing = ["view_order", "view_orderitem"]
    looker = staff_with(*seeing)
    client.force_login(looker)
    body = client.get(page).content.decode()
    assert panel_toman(item.price_snapshot) in body and "۳,۱۴۱,۵۹۲" not in body
    looker.user_permissions.add(
        *Permission.objects.filter(codename__in=["change_order", "change_orderitem"])
    )
    assert "۳,۱۴۱,۵۹۲" in client.get(page).content.decode()


WAITS, OWED = "بازپرداخت در انتظار واریز", "۱۳۳,۳۳۳"


def owe_part_of_the_price(item, operator):
    """Ten days of thirty were used, so what is owed is no figure the order shows elsewhere."""
    today = timezone.localdate()
    with time_machine.travel(timezone.now() - timedelta(days=10)):
        deliver(item, operator, expires_at=today + timedelta(days=19))
    claim(item, operator, reason="stopped_early")
    cancel(item, operator, "warranty_refund")
    assert panel_toman(Refund.objects.get().amount) == f"{OWED} تومان"


@pytest.mark.parametrize("sees_items", [False, True])
def test_the_amount_of_an_owed_refund_is_shown_only_to_who_may_see_refunds(
    client, buyer, plan, operator, sees_items
):
    """Whoever answers the customer still has to know that the money has not gone back."""
    Product.objects.filter(pk=plan.product_id).update(warranty="full_period")
    order, item = queued(buyer, plan, operator)
    owe_part_of_the_price(item, operator)
    queue = reverse("admin:orders_order_changelist")
    change = reverse("admin:orders_order_change", args=[order.pk])

    def pages():
        yield client.get(queue, {"tab": "all"})
        # What the live search reads its rows from.
        yield client.get(queue, {"q": str(order.order_number)})
        yield client.get(change)
        yield client.post(
            reverse("admin:orders_order_support_lookup"),
            {"support_token": order.support_identifier.support_token},
        )
        if sees_items:
            deliver_page = reverse("admin:orders_order_deliver", args=[order.pk, item.pk])
            yield client.get(deliver_page, follow=True)

    items = ["view_orderitem", "change_order", "change_orderitem"] if sees_items else []
    helper = staff_with("view_order", *items)
    client.force_login(helper)
    for page in pages():
        body = page.content.decode()
        assert page.status_code == 200
        assert OWED not in body and WAITS in body
    body = client.get(change).content.decode()
    first = body.split('<section class="order-now"', 1)[1].split("</section>", 1)[0]
    assert '<h2 id="order-now-title">واریز بازپرداخت</h2>' in first and WAITS in first
    assert "حساب شما اجازه‌ی این کار را ندارد." in first
    assert "بدهکار نیستید" not in body

    helper.user_permissions.add(Permission.objects.get(codename="view_refund"))
    for page in pages():
        assert OWED in page.content.decode()


@pytest.mark.parametrize("sees_items", [False, True])
def test_a_refund_owed_beside_other_work_is_named_without_its_amount(
    client, buyer, plan, operator, sees_items
):
    Product.objects.filter(pk=plan.product_id).update(warranty="full_period")
    order, items = paid_order(buyer, operator, [services.OrderLine(plan, 2)])
    owe_part_of_the_price(items[1], operator)
    client.force_login(staff_with("view_order", *(["view_orderitem"] if sees_items else [])))
    body = client.get(reverse("admin:orders_order_change", args=[order.pk])).content.decode()
    # The page starts with the delivery, so the product's own state is what says it.
    products = body.split('id="order-products-title"', 1)[1].split("</section>", 1)[0]
    assert WAITS in products and OWED not in body
