from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.core.formatting import format_toman, to_persian_digits
from apps.orders.models import Order
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.test_paid_cancellation import paid_order

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator(client):
    user = User.objects.create_superuser("report-operator@example.test")
    client.force_login(user)
    return user


def lookup(client, typed):
    return client.post(reverse("admin:orders_order_support_lookup"), {"support_token": typed})


def test_lookup_opens_the_order_from_its_identifier_or_the_customers_line(
    client, operator, buyer, plan
):
    place_order(user=User.objects.create_user("other@example.test"), lines=[OrderLine(plan, 1)])
    order, _items = paid_order(buyer, operator, [OrderLine(plan, 1)])
    identifier = order.support_identifier
    number = to_persian_digits(order.order_number)
    for typed in (
        identifier.support_token,
        identifier.support_token.lower(),
        f"سفارش {number}، شناسه‌ی پشتیبانی {identifier.grouped_token}",
    ):
        response = lookup(client, typed)
        body = response.content.decode()
        assert response.status_code == 200
        assert f"این شناسه‌ی سفارش {number} است." in body
        assert reverse("admin:orders_order_change", args=[order.pk]) in body
        assert reverse("admin:accounts_user_change", args=[buyer.pk]) in body
        assert format_toman(order.total_amount) in body and "سرویس نمونه" in body
        # The identifier is proof the customer holds; the page never shows it back.
        assert identifier.support_token not in body and identifier.grouped_token not in body


def test_lookup_says_plainly_when_nothing_matches(client, operator, buyer, plan):
    place_order(user=buyer, lines=[OrderLine(plan, 1)])
    assert "سفارشی با این شناسه پیدا نکردیم." in lookup(client, "ABCD EFGH JKMN").content.decode()
    assert "در این متن شناسه‌ی پشتیبانی پیدا نکردیم." in lookup(client, "سلام").content.decode()
    assert client.get(reverse("admin:orders_order_support_lookup")).status_code == 200


def test_lookup_shows_the_payment_only_to_who_may_see_payments(client, buyer, plan):
    from django.contrib.auth.models import Permission

    order, _items = paid_order(
        buyer, User.objects.create_superuser("payer@example.test"), [OrderLine(plan, 1)]
    )
    reader = User.objects.create_user("reader@example.test", is_staff=True)
    reader.user_permissions.add(Permission.objects.get(codename="view_order"))
    client.force_login(reader)
    body = lookup(client, order.support_identifier.support_token).content.decode()
    assert "این شناسه‌ی سفارش" in body
    assert "شماره‌ی پیگیری بانک" not in body and "order-bank-reference" not in body


def test_lookup_shows_the_customers_contacts_only_to_who_may_see_accounts(client, plan):
    from django.contrib.auth.models import Permission

    customer = User.objects.create_user(
        "secret.mail@example.test", phone="09121112233", telegram_username="secret_handle"
    )
    order, _items = paid_order(
        customer, User.objects.create_superuser("payer@example.test"), [OrderLine(plan, 1)]
    )
    reader = User.objects.create_user(phone="09125554433", is_staff=True)
    reader.user_permissions.add(Permission.objects.get(codename="view_order"))
    client.force_login(reader)
    account = reverse("admin:accounts_user_change", args=[customer.pk])
    body = lookup(client, order.support_identifier.support_token).content.decode()
    # The order page names the account and nothing more; the lookup shows no more than it.
    assert to_persian_digits(str(customer)) in body
    for hidden in ("secret.mail@example.test", "secret_handle", account):
        assert hidden not in body, hidden
    reader.user_permissions.add(Permission.objects.get(codename="view_user"))
    reader = User.objects.get(pk=reader.pk)
    client.force_login(reader)
    body = lookup(client, order.support_identifier.support_token).content.decode()
    for shown in ("secret.mail@example.test", "secret_handle", account):
        assert shown in body, shown


def test_an_unreadable_identifier_says_checking_is_not_possible_now(client, operator, plan):
    from django.db.models import Value

    from apps.orders.models import OrderSupportIdentifier

    order = place_order(user=User.objects.create_user("a@example.test"), lines=[OrderLine(plan, 1)])
    # A plain Value skips the field's encryption, leaving a row no key can read.
    OrderSupportIdentifier.objects.filter(order=order).update(support_token=Value("gAAAAAbroken"))
    client.raise_request_exception = False
    response = lookup(client, "ABCD EFGH JKMN")
    assert response.status_code == 503
    assert "الان نمی‌توانیم شناسه را بررسی کنیم" in response.content.decode()
    assert "سفارشی با این شناسه پیدا نکردیم." not in response.content.decode()


@pytest.mark.parametrize("codename", ["view_order", "change_order"])
def test_the_sidebar_offers_the_lookup_and_report_to_whoever_may_open_them(client, codename):
    from django.contrib.auth.models import Permission

    staff = User.objects.create_user(f"{codename}@example.test", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename=codename))
    client.force_login(staff)
    home = client.get(reverse("admin:index")).content.decode()
    for page in ("admin:orders_order_support_lookup", "admin:orders_order_report"):
        assert client.get(reverse(page)).status_code == 200
        assert f'href="{reverse(page)}"' in home, page


def test_lookup_and_report_need_the_order_permission(client):
    client.force_login(User.objects.create_user("staff@example.test", is_staff=True))
    assert lookup(client, "ABCD EFGH JKMN").status_code == 403
    assert client.get(reverse("admin:orders_order_report")).status_code == 403


def test_report_groups_orders_and_counts_the_periods_money(client, operator, buyer, plan):
    unpaid = place_order(
        user=User.objects.create_user("other@example.test"), lines=[OrderLine(plan, 1)]
    )
    paid, _items = paid_order(buyer, operator, [OrderLine(plan, 1)])
    response = client.get(reverse("admin:orders_order_report"), {"period": "today"})
    assert response.status_code == 200
    groups = {group["key"]: group for group in response.context["groups"]}
    assert [row["order"] for row in groups["unpaid"]["rows"]] == [unpaid]
    assert [row["order"] for row in groups["current"]["rows"]] == [paid]
    money = response.context["money"]
    assert money["received"] == {"total": paid.total_amount, "count": 1}
    assert money["net"] == paid.total_amount
    assert response.context["products"][0]["count"] == 1
    # Past its time it still holds its stock; it is not among the cancelled ones yet.
    Order.objects.filter(pk=unpaid.pk).update(unpaid_expires_at=timezone.now() - timedelta(hours=2))
    response = client.get(reverse("admin:orders_order_report"), {"period": "today"})
    groups = {group["key"]: group for group in response.context["groups"]}
    assert [row["order"] for row in groups["unpaid"]["rows"]] == [unpaid]
    # An unknown period falls back to the default rather than failing.
    assert client.get(reverse("admin:orders_order_report"), {"period": "x"}).status_code == 200


def test_lookup_names_an_account_without_changing_the_digits_of_its_address(client, plan):
    """A reader who may not see accounts gets the account's name, and an address keeps the
    digits it was written with; a mobile number is half hidden, in the panel's digits."""
    from django.conf import settings
    from django.contrib.auth.models import Permission

    reader = User.objects.create_user(phone="09125554433", is_staff=True)
    reader.user_permissions.add(Permission.objects.get(codename="view_order"))
    client.force_login(reader)
    by_mail = User.objects.create_user("sina0263@example.test")
    by_phone = User.objects.create_user("buyer@example.test", phone="09125557788")
    payer = User.objects.create_superuser("payer@example.test")
    mail_order, _items = paid_order(by_mail, payer, [OrderLine(plan, 1)])
    phone_order, _items = paid_order(by_phone, payer, [OrderLine(plan, 1)])

    body = lookup(client, mail_order.support_identifier.support_token).content.decode()
    assert "sina0263@example.test" in body and "۰۲۶۳" not in body
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    body = lookup(client, phone_order.support_identifier.support_token).content.decode()
    assert "0912•••7788" in body and "۰۹۱۲" not in body and "09125557788" not in body


def test_the_report_calls_a_late_order_late_as_the_list_does(client, operator, buyer, plan):
    order, _items = paid_order(buyer, operator, [OrderLine(plan, 1)])
    order.items.update(due_at=timezone.now() - timedelta(minutes=5))
    body = client.get(reverse("admin:orders_order_report"), {"period": "all"}).content.decode()
    assert 'data-tone="problem" data-state="QUEUED">دیر شده</span>' in body
    assert 'data-tone="problem" data-state="QUEUED">در صف تحویل</span>' not in body
