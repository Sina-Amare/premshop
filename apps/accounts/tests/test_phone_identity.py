"""The mobile number is the account's identity: one normal form, unique in the database."""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.urls import reverse
from django.utils.timezone import now

from apps.accounts.backends import CODE_SIGN_IN
from apps.accounts.models import User

pytestmark = pytest.mark.django_db

BEFORE = [("accounts", "0002_labels_from_the_glossary")]
AFTER = [("accounts", "0003_phone_identity")]
UNUSABLE = "!"  # noqa: S105 - Django's mark for an unusable password


def test_the_phone_is_the_username():
    assert User.USERNAME_FIELD == "phone"
    user = User.objects.create_user("x@example.test", phone="09120000003")
    assert user.get_username() == "09120000003"


def test_two_spellings_of_one_number_are_one_account():
    User.objects.create_user(phone="+98 912 345 6789")

    with pytest.raises(ValidationError):
        User.objects.create_user(phone="۰۹۱۲۳۴۵۶۷۸۹")

    assert User.objects.get().phone == "09123456789"


def test_the_database_itself_refuses_a_second_account_for_a_number():
    User(phone="09123456789").save()

    with pytest.raises(IntegrityError), transaction.atomic():
        User(phone="09123456789").save()


def test_the_database_refuses_a_number_out_of_its_normal_form():
    """The manager normalises, but the panel, a shell or an import reach the table directly."""
    user = User.objects.create_user(phone="09123456789")

    with pytest.raises(IntegrityError), transaction.atomic():
        User.objects.filter(pk=user.pk).update(phone="+989123456789")


def test_an_account_needs_a_phone_or_an_email():
    with pytest.raises(ValueError):
        User.objects.create_user()


def test_accounts_without_a_number_do_not_collide():
    User.objects.create_user("a@example.test")
    User.objects.create_user("b@example.test")

    assert User.objects.filter(phone__isnull=True).count() == 2


def test_two_accounts_may_share_an_email():
    """Email is a contact address now, not a key: a family may share one."""
    User.objects.create_user("family@example.test", phone="09120000001")
    User.objects.create_user("family@example.test", phone="09120000002")

    assert User.objects.filter(email="family@example.test").count() == 2


def migrate(targets):
    executor = MigrationExecutor(connection)
    executor.migrate(targets)
    return executor.loader.project_state(targets).apps


@pytest.fixture
def back_to_the_latest():
    yield
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.mark.django_db(transaction=True)
def test_the_migration_keeps_an_account_and_goes_back(back_to_the_latest):
    migrate(BEFORE).get_model("accounts", "User").objects.create(
        email="owner@example.test",
        password=UNUSABLE,
        phone="",
    )

    user = migrate(AFTER).get_model("accounts", "User").objects.get()
    assert user.phone is None and user.email == "owner@example.test"

    assert migrate(BEFORE).get_model("accounts", "User").objects.get().phone == ""


@pytest.mark.django_db(transaction=True)
def test_going_back_is_refused_while_an_account_has_no_email(back_to_the_latest):
    migrate(AFTER).get_model("accounts", "User").objects.create(
        phone="09120000004", password=UNUSABLE
    )

    with pytest.raises(RuntimeError, match="no email"):
        migrate(BEFORE)


@pytest.mark.django_db(transaction=True)
def test_going_back_is_refused_while_two_accounts_share_an_email(back_to_the_latest):
    users = migrate(AFTER).get_model("accounts", "User").objects
    users.create(phone="09120000005", email="shared@example.test", password=UNUSABLE)
    users.create(phone="09120000006", email="Shared@Example.test", password=UNUSABLE)

    with pytest.raises(RuntimeError, match="share an email"):
        migrate(BEFORE)


def test_moving_an_account_to_a_new_number_signs_out_the_old_one(admin_client, client):
    customer = User.objects.create_user(phone="09121112233", is_verified=True)
    client.force_login(customer, backend=CODE_SIGN_IN)
    assert client.get(reverse("account")).status_code == 200

    moved = admin_client.post(
        reverse("admin:accounts_user_change", args=[customer.pk]),
        {"phone": "0912 444 5566", "is_active": "on", "own_password": "password"},
    )

    assert moved.status_code == 302
    customer.refresh_from_db()
    assert customer.phone == "09124445566"
    assert not customer.is_verified, "the new number is proven by its first code"
    assert client.get(reverse("account")).status_code == 302


def test_the_account_page_says_a_number_change_goes_through_support(client):
    customer = User.objects.create_user(phone="09121112233", is_verified=True)
    client.force_login(customer, backend=CODE_SIGN_IN)

    body = client.get(reverse("account")).content.decode()

    assert "data-phone-change" in body
    assert "برای تغییر شماره‌ی موبایل به پشتیبانی پیام بدهید." in body


@pytest.mark.parametrize("staff", [False, True])
def test_switching_an_account_off_and_on_brings_no_old_device_back(admin_client, client, staff):
    password = "x-Long-enough-1" if staff else None
    user = User.objects.create_user(phone="09121112233", password=password, is_staff=staff)
    page = reverse("admin:index") if staff else reverse("account")
    if staff:
        from apps.accounts import totp

        secret, _ = totp.provision_for_user(user)
        client.post(
            reverse("admin:login"),
            {
                "username": user.phone,
                "password": password,
                "otp_code": totp.code_at(secret),
                "next": page,
            },
        )
    else:
        client.force_login(user, backend=CODE_SIGN_IN)
    assert client.get(page).status_code == 200

    change = reverse("admin:accounts_user_change", args=[user.pk])
    fields = {"phone": user.phone, "own_password": "password"} | (
        {"is_staff": "on"} if staff else {}
    )
    for posted in (fields, {**fields, "is_active": "on"}):
        assert admin_client.post(change, posted).status_code == 302

    user.refresh_from_db()
    assert user.is_active
    assert client.get(page).status_code == 302


def test_a_customer_can_sign_out_of_every_device(client):
    customer = User.objects.create_user(phone="09121112233", is_verified=True)
    other = Client()
    for device in (client, other):
        device.force_login(customer, backend=CODE_SIGN_IN)
    assert 'name="everywhere"' in client.get(reverse("account")).content.decode()

    client.post(reverse("logout"), {"everywhere": "1"})

    assert client.get(reverse("account")).status_code == 302
    assert other.get(reverse("account")).status_code == 302


def test_an_ordinary_sign_out_leaves_the_other_devices(client):
    customer = User.objects.create_user(phone="09121112233", is_verified=True)
    other = Client()
    for device in (client, other):
        device.force_login(customer, backend=CODE_SIGN_IN)

    client.post(reverse("logout"))

    assert other.get(reverse("account")).status_code == 200


def test_moving_an_account_to_a_new_number_also_drops_its_telegram(admin_client):
    customer = User.objects.create_user(
        phone="09121112233", telegram_id=777, telegram_username="old", telegram_linked_at=now()
    )

    admin_client.post(
        reverse("admin:accounts_user_change", args=[customer.pk]),
        {"phone": "0912 444 5566", "is_active": "on", "own_password": "password"},
    )

    customer.refresh_from_db()
    assert customer.phone == "09124445566"
    assert customer.telegram_id is None and customer.telegram_linked_at is None
