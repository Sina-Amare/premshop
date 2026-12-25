"""An account with neither a number nor an email still has a name in the panel."""

import pytest
from django.urls import reverse

from apps.accounts.models import User
from apps.orders.models import Order

pytestmark = pytest.mark.django_db

UNNAMED = "بدون شماره و ایمیل"


@pytest.fixture
def unnamed():
    return User.objects.create(phone=None, email="")


def test_an_account_with_no_number_or_email_is_named_as_such(unnamed):
    assert str(unnamed) == UNNAMED
    # Outside a page of the panel nobody has been asked whether they may read the number.
    assert str(User(phone="09120000001")) == "\u2066۰۹۱۲•••۰۰۰۱\u2069"
    assert str(User(email="buyer@example.test")) == "buyer@example.test"


def test_the_panel_names_it_in_the_order_list_the_order_and_the_users_list(
    client, admin_user, unnamed
):
    order = Order.objects.create(user=unnamed, subtotal=0, total_amount=0)
    client.force_login(admin_user)
    pages = {
        "order list": reverse("admin:orders_order_changelist") + "?tab=all",
        "order page": reverse("admin:orders_order_change", args=[order.pk]),
        "users list": reverse("admin:accounts_user_changelist"),
        "user page": reverse("admin:accounts_user_change", args=[unnamed.pk]),
    }
    for name, url in pages.items():
        assert UNNAMED in client.get(url).content.decode(), name
