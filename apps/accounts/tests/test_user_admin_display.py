"""How the users list and the user page name an account."""

import re

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils.html import strip_tags

from apps.accounts.models import User
from apps.core.formatting import to_persian_digits

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator(client) -> User:
    user = User.objects.create_superuser("owner@example.test")
    client.force_login(user)
    return user


def test_deleting_staff_who_changed_an_order_names_the_status_changes_in_persian(
    client, operator, settings
):
    from cryptography.fernet import Fernet

    from apps.cart.tests.conftest import plan as make_plan
    from apps.orders.services import OrderLine, cancel_unpaid_order, place_order

    settings.FIELD_ENCRYPTION_KEY = Fernet.generate_key().decode()
    settings.FIELD_ENCRYPTION_KEY_FALLBACKS = []
    helper = User.objects.create_superuser("helper@example.test")
    buyer = User.objects.create_user("buyer@gmail.com")
    order = place_order(user=buyer, lines=[OrderLine(make_plan.__wrapped__(), 1)])
    cancel_unpaid_order(order_id=order.pk, actor=helper, note="لغو آزمایشی")
    body = client.get(reverse("admin:accounts_user_delete", args=[helper.pk])).content.decode()
    assert "helper@example.test" in body, "positive control: the confirmation"
    assert "order item event" not in body.lower()
    assert "تغییر وضعیت محصول سفارش" in body


def test_the_users_list_reads_a_number_in_persian_digits_and_links_an_email_only_account(
    client, operator
):
    User.objects.create_user(phone="09123334455")
    User.objects.create_user("only-email@example.test")
    body = client.get(reverse("admin:accounts_user_changelist")).content.decode()
    assert "۰۹۱۲۳۳۳۴۴۵۵" in body and "09123334455" not in body
    # The email column links too, so a row with no number is not left to a dash.
    link = re.search(r'<a href="[^"]*/change/[^"]*"[^>]*>\s*only-email@example\.test', body)
    assert link, "an account with only an email opens from its address"


def test_a_refused_save_keeps_the_page_named_for_the_saved_account(client, operator):
    mine = User.objects.create_user(phone="09125556677")
    User.objects.create_user(phone="09128889900")
    response = client.post(
        reverse("admin:accounts_user_change", args=[mine.pk]),
        {"phone": "09128889900", "is_active": "on"},
    )
    body = response.content.decode()
    assert response.status_code == 200 and "errorlist" in body, "positive control: it was refused"
    # The title and the crumb come before the form, whose field keeps what was typed.
    header = body.split('name="phone"', 1)[0]
    other = "09128889900"
    assert "۰۹۱۲۵۵۵۶۶۷۷" in header, "the tab and the crumb write the number in the panel's digits"
    assert other not in header and to_persian_digits(other) not in header


def test_deleting_an_account_lists_no_permission_link_rows(client, operator):
    """«User_user_permissions object (207)» under a table name built from English."""
    from django.contrib.auth.models import Permission

    staff = User.objects.create_user("staffer@example.test", "x", is_staff=True)
    staff.user_permissions.set(Permission.objects.filter(codename__in=["view_order", "view_user"]))
    body = client.get(reverse("admin:accounts_user_delete", args=[staff.pk])).content.decode()
    assert "staffer@example.test" in body, "positive control: the confirmation is shown"
    assert "User_user_permissions" not in body and "user_permissions" not in body


def test_deleting_a_customer_names_their_cart_in_persian(client, operator):
    from apps.cart.models import Cart, CartItem
    from apps.cart.tests.conftest import plan as make_plan

    customer = User.objects.create_user(phone="09121234567")
    cart = Cart.objects.create(user=customer)
    CartItem.objects.create(cart=cart, plan=make_plan.__wrapped__(), quantity=1)
    body = client.get(reverse("admin:accounts_user_delete", args=[customer.pk])).content.decode()
    assert "09121234567" in body or "۰۹۱۲۱۲۳۴۵۶۷" in body, "positive control: the confirmation"
    for english in ("Cart ", "Carts", "Cart item", "Cart items"):
        assert english not in body, english
    assert "سبد خرید" in body


def test_an_inactive_account_reads_its_state_and_its_words_as_one_line(client, operator):
    """The pill and «بدون شماره» stood on two lines, one against the other."""
    User.objects.create_user("off@example.test", is_active=False)
    body = client.get(reverse("admin:accounts_user_changelist")).content.decode()
    pill = '<span class="panel-pill" data-tone="closed">غیرفعال</span>'
    assert f'<span class="user-off">{pill} بدون شماره</span>' in body


def test_who_may_only_look_reads_a_number_in_the_panels_digits(client):
    staff = User.objects.create_user("looker@example.test", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_user"))
    buyer = User.objects.create_user(phone="09123456789")
    client.force_login(staff)
    page = client.get(reverse("admin:accounts_user_change", args=[buyer.pk]))
    words = strip_tags(page.content.decode())
    assert to_persian_digits(buyer.phone) in words and buyer.phone not in words


def test_the_english_panel_labels_the_users_fields_in_english(client, operator):
    client.cookies["django_language"] = "en"
    body = client.get(reverse("admin:accounts_user_change", args=[operator.pk])).content.decode()
    for label in ("Mobile number", "Email", "Active", "Panel access"):
        assert label in body, label
    assert "شماره‌ی موبایل" not in body
