"""Staff holding the people permissions move a customer to a new number and nothing more:
no staff account, no panel switch, no account of their own."""

from __future__ import annotations

from html import unescape

import pytest
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Product
from apps.core import ratelimit
from apps.core.admin_site import PASSWORD_BACKEND
from apps.orders.models import Order

pytestmark = pytest.mark.django_db

PASSWORD = "x-Long-enough-1"  # noqa: S105 — a made-up one
OWN = {"own_password": PASSWORD}


@pytest.fixture
def helper(client):
    staff = User.objects.create_user(phone="09120000011", password=PASSWORD, is_staff=True)
    staff.user_permissions.set(
        Permission.objects.filter(codename__in=["view_user", "change_user", "delete_user"])
    )
    client.force_login(staff, backend=PASSWORD_BACKEND)
    return staff


def change_url(user: User) -> str:
    return reverse("admin:accounts_user_change", args=[user.pk])


def delete_url(user: User) -> str:
    return reverse("admin:accounts_user_delete", args=[user.pk])


def test_a_helper_still_moves_a_customer_to_a_new_number(client, helper):
    customer = User.objects.create_user(phone="09121112233")

    response = client.post(change_url(customer), {"phone": "09124445566", "is_active": "on", **OWN})

    assert response.status_code == 302
    customer.refresh_from_db()
    assert customer.phone == "09124445566"


@pytest.mark.parametrize(
    ("typed", "said"),
    [("", "رمز عبور خودتان را وارد کنید."), ("not-it", "رمز عبور درست نیست.")],
)
def test_an_open_session_alone_changes_no_account(client, helper, typed, said):
    """Whoever sits at a panel left open could move a customer's account to their own number."""
    customer = User.objects.create_user(phone="09121112233")
    data = {"phone": "09124445566", "is_active": "on", "own_password": typed}

    refused = client.post(change_url(customer), data)

    form = refused.context["adminform"].form
    assert form.errors == {"own_password": [said]}
    assert 'value="09124445566"' in refused.text, "what was typed is kept"
    customer.refresh_from_db()
    assert customer.phone == "09121112233"
    # Saved as it stands, the page asks for nothing.
    same = {"phone": "09121112233", "is_active": "on"}
    assert client.post(change_url(customer), same).status_code == 302


def test_a_number_that_is_taken_says_by_whom_and_what_to_do(client, helper):
    """A customer with a new number signs in with it first, and that makes a second account."""
    customer = User.objects.create_user(phone="09121112233")
    second = User.objects.create_user(phone="09124445566")
    data = {"phone": "09124445566", "is_active": "on", **OWN}

    def said() -> str:
        [error] = client.post(change_url(customer), data).context["adminform"].form.errors["phone"]
        return error

    taken = "این شماره برای حساب دیگری ثبت شده است."
    may_delete = Permission.objects.get(codename="delete_user")
    helper.user_permissions.remove(may_delete)
    assert said() == taken, "a helper who may delete nobody is not told to"
    helper.user_permissions.add(may_delete)
    assert "سفارشی ندارد" in said() and "پیدا و حذف کنید" in said()
    # Nor is anyone, of an account the history needs.
    history = LogEntry.objects.create(
        user=second,
        content_type=ContentType.objects.get_for_model(Product),
        object_id="1",
        object_repr="Spotify",
        action_flag=CHANGE,
    )
    assert said() == taken
    history.delete()
    Order.objects.create(user=second, subtotal=0, total_amount=0)
    assert "سفارش دارد" in said() and "حذف کنید" not in said()
    # Of an account that enters the panel only the owner is told more.
    User.objects.filter(pk=second.pk).update(is_staff=True)
    assert said() == taken
    owner = User.objects.create_superuser("owner@example.test", PASSWORD, phone="09125556677")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    data["own_password"] = PASSWORD
    assert "وارد پنل می‌شود" in said()
    client.force_login(helper, backend=PASSWORD_BACKEND)

    Order.objects.filter(user=second).delete()
    second.delete()
    assert client.post(change_url(customer), data).status_code == 302
    customer.refresh_from_db()
    assert customer.phone == "09124445566"


def test_guesses_of_the_own_password_are_limited_and_a_right_one_leaves_no_trace(client, helper):
    customer = User.objects.create_user(phone="09121112233")
    data = {"phone": "09124445566", "is_active": "on", "own_password": PASSWORD}
    assert client.post(change_url(customer), data).status_code == 302
    assert "رمز" not in str(LogEntry.objects.get().get_change_message())

    back = {"phone": "09121112233", "is_active": "on"}
    for _ in range(ratelimit.LOGIN_ATTEMPTS_PER_PHONE.times):
        client.post(change_url(customer), {**back, "own_password": "not-it"})
    refused = client.post(change_url(customer), {**back, **OWN})

    assert refused.context["adminform"].form.errors == {
        "own_password": ["رمز عبور را ۱۰ بار اشتباه زدید. ۱۵ دقیقه صبر کنید و دوباره امتحان کنید."]
    }


def test_saving_many_accounts_does_not_spend_the_networks_sign_in_tries(client, helper):
    customer = User.objects.create_user(phone="09124445566")
    # As if other people behind the same address had typed wrong passwords.
    for _ in range(ratelimit.LOGIN_ATTEMPTS_PER_IP.times - 1):
        ratelimit.hit(ratelimit.LOGIN_ATTEMPTS_PER_IP, "127.0.0.1")
    for number in ("09124445567", "09124445568"):
        data = {"phone": number, "is_active": "on", **OWN}
        assert client.post(change_url(customer), data).status_code == 302
    assert ratelimit.remaining(ratelimit.LOGIN_ATTEMPTS_PER_IP, "127.0.0.1") == 1


def test_the_history_keeps_the_old_and_the_new_number(client, helper):
    """«شماره‌ی موبایل» alone did not say which number to give back after a slip."""
    customer = User.objects.create_user(phone="09121112233")

    client.post(change_url(customer), {"phone": "09124445566", "is_active": "", **OWN})
    client.post(change_url(customer), {"phone": "", "is_active": "", **OWN})

    page = client.get(reverse("admin:accounts_user_history", args=[customer.pk])).text
    assert "شماره‌ی موبایل از ۰۹۱۲۱۱۱۲۲۳۳ به ۰۹۱۲۴۴۴۵۵۶۶ و فعال" in unescape(page)
    assert "شماره‌ی موبایل از ۰۹۱۲۴۴۴۵۵۶۶ به خالی" in unescape(page)


def test_an_account_that_enters_the_panel_keeps_a_number(client):
    """The panel is entered with the number, so without one its owner is shut out for good."""
    owner = User.objects.create_superuser("owner@example.test", "pw", phone="09125556677")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    data = {"phone": "", "email": owner.email, "is_active": "on", "is_staff": "on"}
    response = client.post(change_url(owner), data)
    assert "phone" in response.context["adminform"].form.errors
    owner.refresh_from_db()
    assert owner.phone == "09125556677"


def test_the_number_says_who_is_signed_out_when_it_changes(client):
    """Only the mark of an account without a password is made anew (save_model), so a lost phone
    stays signed in to the account of whoever has one."""
    signed_out = "مشتری از همه‌ی دستگاه‌هایش خارج می‌شود"
    owner = User.objects.create_superuser("owner@example.test", "pw", phone="09125556677")
    customer = User.objects.create_user(phone="09121112233")
    client.force_login(owner, backend=PASSWORD_BACKEND)

    assert signed_out in client.get(change_url(customer)).content.decode()
    own = client.get(change_url(owner)).content.decode()
    assert signed_out not in own and "از دستگاه‌هایش خارج نمی‌شود" in own


def test_a_helper_cannot_open_the_panel_to_a_customer(client, helper):
    customer = User.objects.create_user(phone="09121112233")

    page = client.get(change_url(customer)).content.decode()
    client.post(
        change_url(customer), {"phone": "09121112233", "is_active": "on", "is_staff": "on", **OWN}
    )

    assert 'name="is_staff"' not in page
    customer.refresh_from_db()
    assert customer.is_active and not customer.is_staff


def test_a_helper_turns_off_a_customer_as_the_delete_page_advises(client, helper):
    """A customer with orders is not deleted; the page says to untick «فعال» on theirs."""
    customer = User.objects.create_user(phone="09121112233")

    page = client.get(change_url(customer)).content.decode()
    client.post(change_url(customer), {"phone": "09121112233", **OWN})

    assert 'name="is_active"' in page
    customer.refresh_from_db()
    assert not customer.is_active


@pytest.mark.parametrize("superuser", [True, False])
def test_a_helper_cannot_change_or_delete_a_staff_account(client, helper, superuser):
    target = User.objects.create_user(phone="09125556677", is_staff=True, is_superuser=superuser)

    changed = client.post(change_url(target), {"phone": "09129998877"})
    asked = client.get(delete_url(target))
    deleted = client.post(delete_url(target), {"post": "yes"})

    assert (changed.status_code, asked.status_code, deleted.status_code) == (403, 403, 403)
    target.refresh_from_db()
    assert target.phone == "09125556677" and target.is_active


def test_a_bulk_delete_with_a_staff_account_selected_deletes_nobody(client, helper):
    customer = User.objects.create_user(phone="09121112233")
    owner = User.objects.create_superuser("owner@example.test", phone="09125556677")

    response = client.post(
        reverse("admin:accounts_user_changelist"),
        {"action": "delete_selected", "_selected_action": [customer.pk, owner.pk], "post": "yes"},
    )

    assert response.status_code == 403
    assert User.objects.filter(pk__in=[customer.pk, owner.pk]).count() == 2


def test_the_bulk_delete_question_agrees_with_people(admin_client):
    picked = [User.objects.create_user(phone=f"0912111223{n}").pk for n in (1, 2)]

    body = admin_client.post(
        reverse("admin:accounts_user_changelist"),
        {"action": "delete_selected", "_selected_action": picked},
    ).content.decode()

    assert "۲ کاربر حذف شوند؟" in body


def test_a_refused_bulk_delete_names_only_the_accounts_that_stay(admin_client):
    """It listed every chosen account, so nobody could tell which one stood in the way."""
    buyer, stranger = (User.objects.create_user(phone=f"0912111224{n}") for n in (1, 2))
    order = Order.objects.create(user=buyer, subtotal=0, total_amount=0)

    page = admin_client.post(
        reverse("admin:accounts_user_changelist"),
        {"action": "delete_selected", "_selected_action": [buyer.pk, stranger.pk], "post": "yes"},
    )

    assert User.objects.filter(pk__in=[buyer.pk, stranger.pk]).count() == 2
    listed = page.content.decode().split('class="delete-page__list"', 1)[1].split("</ul>", 1)[0]
    assert change_url(buyer) in listed and str(order) in listed
    assert change_url(stranger) not in listed
    assert "تیک این‌ها را بردارید و برای بقیه دوباره حذف را بزنید." in page.content.decode()


def test_an_account_that_wrote_history_stays_with_it(client, helper, admin_client):
    """The history of a price is this account's lines: they went with it, so nobody could say
    any more who changed what."""
    left = User.objects.create_user(phone="09121112250")
    product = ContentType.objects.get_for_model(Product)
    LogEntry.objects.create(
        user=left, content_type=product, object_id="1", object_repr="Spotify", action_flag=CHANGE
    )
    stranger = User.objects.create_user(phone="09121112251")
    several = {
        "action": "delete_selected",
        "_selected_action": [left.pk, stranger.pk],
        "post": "yes",
    }

    for session in (client, admin_client):
        one = session.post(delete_url(left), {"post": "yes"})
        both = session.post(reverse("admin:accounts_user_changelist"), several)
        assert (one.status_code, both.status_code) == (200, 200)
        assert "تاریخچه‌ی فروشگاه" in one.text and "تاریخچه‌ی فروشگاه" in both.text
        assert "Spotify" not in one.text
        assert change_url(left) in both.text and change_url(stranger) not in both.text
    assert LogEntry.objects.filter(user=left).count() == 1
    # Positive control: an account that did nothing goes.
    assert client.post(delete_url(stranger), {"post": "yes"}).status_code == 302


def test_nobody_deletes_or_deactivates_their_own_account(client, helper, admin_user):
    owner = Client()
    owner.force_login(admin_user, backend=PASSWORD_BACKEND)

    for session, account in ((client, helper), (owner, admin_user)):
        assert session.post(delete_url(account), {"post": "yes"}).status_code == 403
    page = owner.get(change_url(admin_user)).content.decode()
    owner.post(change_url(admin_user), {"phone": admin_user.phone})

    assert User.objects.filter(pk__in=[helper.pk, admin_user.pk]).count() == 2
    assert 'name="is_active"' not in page and 'name="is_staff"' not in page
    admin_user.refresh_from_db()
    assert admin_user.is_active and admin_user.is_staff


@pytest.mark.parametrize("lookup", ["password__startswith", "password", "password__isnull"])
def test_the_list_never_answers_a_question_about_a_password(client, helper, admin_user, lookup):
    """?password__startswith=pbkdf2… answered with one row or none, so a helper could read the
    owner's stored hash character by character."""
    url = reverse("admin:accounts_user_changelist")
    for account in (helper, admin_user):
        client.force_login(account)
        assert client.get(url, {lookup: "p"}).status_code == 400, account
        # Positive control: the list's own filters and a plain field still work.
        assert client.get(url, {"is_staff__exact": "1"}).status_code == 200
        assert client.get(url, {"phone": "09120000000"}).status_code == 200
