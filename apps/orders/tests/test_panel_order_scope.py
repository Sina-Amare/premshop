from unittest.mock import patch

import pytest
from django.contrib import admin
from django.urls import reverse

from apps.orders.models import Order
from apps.orders.tests.test_delivery import queued
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("name", "method", "extra", "status"),
    [
        ("orders_order_input_action", "post", ["receive"], 400),
        ("orders_order_item_action", "post", ["cancel"], 400),
        ("orders_order_reveal_delivery", "get", [], 302),
        ("orders_order_reveal_customer_input", "get", [], 302),
        ("orders_order_reveal_claim_detail", "get", [], 302),
        ("orders_order_deliver", "get", [], 200),
    ],
)
def test_order_work_consults_the_object_view_policy(
    client, buyer, plan, operator, name, method, extra, status
):
    order, item = queued(buyer, plan, operator)
    client.force_login(operator)
    url = reverse(f"admin:{name}", args=[order.pk, item.pk, *extra])
    order_admin = type(admin.site._registry[Order])
    original = order_admin.has_view_permission
    with patch.object(
        order_admin, "has_view_permission", autospec=True, side_effect=original
    ) as permission:
        response = getattr(client, method)(url)
    assert response.status_code == status
    assert any(order in call.args for call in permission.call_args_list)
