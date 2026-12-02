"""Panel pages that once left the operator with nowhere to go, or nothing to read."""

import pytest
from django.urls import reverse

from apps.orders.models import Order

pytestmark = pytest.mark.django_db


def test_show_all_on_an_order_tab_opens_every_order(client, admin_user):
    Order.objects.create(user=admin_user, subtotal=0, total_amount=0)
    client.force_login(admin_user)

    body = client.get(reverse("admin:orders_order_changelist") + "?tab=unpaid").content.decode()

    assert 'href="?tab=all"' in body
    assert 'href="?"' not in body


def test_an_order_with_no_history_says_so(client, admin_user):
    order = Order.objects.create(user=admin_user, subtotal=0, total_amount=0)
    client.force_login(admin_user)

    body = client.get(reverse("admin:orders_order_change", args=[order.pk])).content.decode()

    assert "برای این سفارش هنوز چیزی ثبت نشده است." in body


# templates/unfold/helpers/welcomemsg.html copies this version of Unfold's header, so an
# upgrade that changes the original must be read into the copy before it ships.
UNFOLD_HEADER_SHA256 = "bf6a90e646e4e6fc1a7f8a86eed67eab211018149e1176e9b57c4f74a00d6c5a"


def test_unfold_header_is_the_one_our_copy_follows():
    import hashlib
    from pathlib import Path

    import unfold

    original = Path(unfold.__file__).parent / "templates/unfold/helpers/welcomemsg.html"
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    assert digest == UNFOLD_HEADER_SHA256, (
        "Unfold changed its header: compare it with templates/unfold/helpers/welcomemsg.html,"
        f" then pin {digest}"
    )


def test_the_menu_button_is_a_named_button(client, admin_user):
    client.force_login(admin_user)

    body = client.get(reverse("admin:index")).content.decode()

    assert 'class="panel-menu-toggle' in body and 'aria-label="منو"' in body
