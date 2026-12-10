from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from apps.orders import admin as order_admin
from apps.orders.models import CredentialAccessLog
from apps.orders.tests.test_delivery import form_data, queued
from apps.orders.tests.test_input_clock import event_id
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("name", "action", "service_name"),
    [
        ("orders_order_input_action", "receive", "receive_input"),
        ("orders_order_item_action", "cancel", "cancel_paid_item"),
        ("orders_order_reveal_delivery", None, "reveal_delivery"),
        ("orders_order_reveal_customer_input", None, "reveal_customer_input"),
        ("orders_order_reveal_claim_detail", None, "reveal_claim_detail"),
        ("orders_order_deliver", None, "deliver_item"),
    ],
)
def test_order_view_refusal_stops_item_work(
    client, buyer, plan, operator, monkeypatch, name, action, service_name
):
    order, item = queued(buyer, plan, operator)
    status, events = item.status, item.events.count()
    accesses = CredentialAccessLog.objects.filter(order_item=item)
    access_count = accesses.count()
    client.force_login(operator)

    original = order_admin.OrderAdmin.has_view_permission

    def may_view(model_admin, request, obj=None):
        if obj == order:
            return False
        return original(model_admin, request, obj)

    monkeypatch.setattr(order_admin.OrderAdmin, "has_view_permission", may_view)
    args = [order.pk, item.pk]
    if action:
        args.append(action)
    url = reverse(f"admin:{name}", args=args)
    data = {"expected_event_id": event_id(item)}
    if service_name == "deliver_item":
        data = form_data(item, "confirm")
    refusal = ValidationError("Service refused the request.") if action else None
    with patch.object(order_admin, service_name, return_value=None, side_effect=refusal) as service:
        responses = [] if action else [client.get(url)]
        responses.append(client.post(url, data))

    assert [response.status_code for response in responses] == [403] * len(responses)
    service.assert_not_called()
    item.refresh_from_db()
    assert item.status == status
    assert item.events.count() == events
    assert accesses.count() == access_count
