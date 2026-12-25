"""Support reads an account in the panel: its state in words and its orders beside it."""

import re

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse

from apps.accounts.models import User
from apps.cart.tests.conftest import plan as plan
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.conftest import encryption_keys as encryption_keys

pytestmark = pytest.mark.django_db
LIST = "admin:accounts_user_changelist"


@pytest.fixture
def customer():
    return User.objects.create_user(phone="09123334455", email="customer@example.test")


@pytest.fixture
def order(customer, plan):
    return place_order(user=customer, lines=[OrderLine(plan, 1)])


def row_of(body, user):
    return next(
        row
        for row in re.findall(r"<tr.*?</tr>", body.split('id="result_list"', 1)[1], re.S)
        if f"/user/{user.pk}/change/" in row
    )


def staff(client, *codenames):
    user = User.objects.create_user("support-list@example.test", is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    client.force_login(user)
    return user


def test_a_customer_without_panel_access_is_not_shown_as_a_fault(client, customer):
    client.force_login(User.objects.create_superuser("owner@example.test"))
    User.objects.filter(pk=customer.pk).update(is_verified=True)
    row = row_of(client.get(reverse(LIST)).text, customer)
    assert "فعال" in row and "ندارد" in row
    assert "cancel" not in row and "check_circle" not in row
    User.objects.filter(pk=customer.pk).update(is_active=False)
    row = row_of(client.get(reverse(LIST)).text, customer)
    assert "غیرفعال" in row


def test_the_account_page_leads_to_its_orders_and_back(client, customer, order):
    client.force_login(User.objects.create_superuser("owner@example.test"))
    assert "۱" in row_of(client.get(reverse(LIST)).text, customer)
    page = client.get(reverse("admin:accounts_user_change", args=[customer.pk]))
    [(shown, link, states)] = page.context["recent_orders"]
    assert shown == order and states
    assert link.startswith(reverse("admin:orders_order_change", args=[order.pk]) + "?return_to=")
    assert client.get(link).context["list_url"] == page.wsgi_request.path
    # The whole list, already narrowed to this customer.
    found = client.get(page.context["orders_url"])
    assert list(found.context["cl"].result_list) == [order]


def test_orders_are_not_shown_to_staff_who_may_not_see_them(client, customer, order):
    staff(client, "view_user", "change_user")
    body = client.get(reverse(LIST)).text
    assert "field-order_count" not in body
    page = client.get(reverse("admin:accounts_user_change", args=[customer.pk]))
    assert page.status_code == 200
    assert "recent_orders" not in page.context
    assert reverse("admin:orders_order_change", args=[order.pk]) not in page.text


def test_a_refused_delete_names_the_orders_only_to_who_may_see_them(client, customer, order):
    helper = staff(client, "view_user", "delete_user")
    one = reverse("admin:accounts_user_delete", args=[customer.pk])
    several = {"action": "delete_selected", "_selected_action": [customer.pk]}

    def pages():
        return [client.get(one).text, client.post(reverse(LIST), several).text]

    for page in pages():
        assert "حذف نمی‌شود" in page or "حذف نشد" in page
        assert str(order) not in page and f"/orders/order/{order.pk}/" not in page
    helper.user_permissions.add(Permission.objects.get(codename="view_order"))
    for page in pages():
        assert str(order) in page


def test_the_orders_of_an_address_that_ends_anothers_are_only_its_own(client, customer, plan):
    """The link searches by address: ali@example.test brought the orders of vali@ as well."""
    staff(client, "view_user", "change_user", "view_order")
    ali = User.objects.create_user("ali@example.test")
    vali = User.objects.create_user("vali@example.test")
    mine = place_order(user=ali, lines=[OrderLine(plan, 1)])
    place_order(user=vali, lines=[OrderLine(plan, 1)])

    page = client.get(reverse("admin:accounts_user_change", args=[ali.pk]))
    found = client.get(page.context["orders_url"])
    assert list(found.context["cl"].result_list) == [mine]
