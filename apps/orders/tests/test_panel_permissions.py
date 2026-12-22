"""The order pages offer a staff account only the actions its permissions let it finish."""

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse

from apps.core.formatting import panel_toman
from apps.orders import services
from apps.orders.tests.test_delivery import deliver, queued, staff_with
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("state", ["queued", "delivered"])
def test_view_only_staff_get_no_links_to_pages_that_need_change_rights(
    client, buyer, plan, operator, state
):
    order, item = queued(buyer, plan, operator)
    if state == "delivered":
        deliver(item, operator)
    change = reverse("admin:orders_order_change", args=[order.pk])
    action = reverse("admin:orders_order_deliver", args=[order.pk, item.pk])
    reveal = reverse("admin:orders_order_reveal_delivery", args=[order.pk, item.pk])
    client.force_login(operator)
    assert action in client.get(change).content.decode()

    client.force_login(staff_with("view_order", "view_orderitem"))
    response = client.get(change)

    assert response.status_code == 200
    body = response.content.decode()
    assert action not in body
    # Reading a delivery is a view right, so its button stays.
    assert (reveal in body) == (state == "delivered")


def test_a_customer_kept_by_orders_is_shown_the_orders_that_keep_them(client, buyer, plan):
    order = services.place_order(user=buyer, lines=[services.OrderLine(plan, 1)])
    staff = staff_with("view_user", "delete_user")
    client.force_login(staff)

    body = client.post(
        reverse("admin:accounts_user_changelist"),
        {"action": "delete_selected", "_selected_action": [buyer.pk]},
    ).content.decode()

    assert str(order) in body
    assert "<li>سفارش</li>" not in body
    assert "در صفحه‌ی کاربر خودش" in body and "همین کاربر" not in body


@pytest.mark.parametrize("sees_items", [False, True])
def test_every_account_that_opens_an_order_sees_what_it_contains(
    client, buyer, plan, operator, sees_items
):
    order, item = queued(buyer, plan, operator)
    codenames = ["view_order", "change_order", "view_payment"]
    client.force_login(staff_with(*codenames, *(["view_orderitem"] if sees_items else [])))
    body = client.get(reverse("admin:orders_order_change", args=[order.pk])).content.decode()
    products = body.split('id="order-products-title"', 1)[1].split("</section>", 1)[0]
    assert item.product_snapshot["name"] in products
    if not sees_items:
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
