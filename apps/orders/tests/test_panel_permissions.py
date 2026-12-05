"""The order pages offer a staff account only the actions its permissions let it finish."""

import pytest
from django.urls import reverse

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
    assert "در صفحه‌ی هر کاربر" in body and "همین کاربر" not in body
