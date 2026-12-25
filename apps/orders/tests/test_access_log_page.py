"""The panel's page of who opened customers' confidential details, across every order."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import User
from apps.orders.models import CredentialAccessLog
from apps.orders.tests.test_delivery import NOTE, VALUE, deliver, queued
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = pytest.mark.django_db

LIST = "admin:orders_credentialaccesslog_changelist"
# 00:15 in Tehran on Friday the 4th of Dey, which is still the evening before in UTC.
FRIDAY = datetime(2026, 12, 24, 20, 45, tzinfo=UTC)
THURSDAY = datetime(2026, 12, 24, 20, 15, tzinfo=UTC)


def colleague(phone: str, *codenames: str) -> User:
    user = User.objects.create_user(phone=phone, is_staff=True)
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    return user


@pytest.fixture
def item(buyer, plan, operator):
    _order, item = queued(buyer, plan, operator)
    deliver(item, operator, note=NOTE)
    return item


def opened(item, user, at=FRIDAY, **changes) -> CredentialAccessLog:
    return CredentialAccessLog.objects.create(
        **{
            "order_item": item,
            "user": user,
            "ip": "198.51.100.7",
            "target": "delivery",
            "created_at": at,
            **changes,
        }
    )


def rows(client, **query) -> list[int]:
    return [row.pk for row in client.get(reverse(LIST), query).context["cl"].result_list]


def test_only_the_owner_and_whoever_is_given_it_may_open_it(client, operator, item):
    page = opened(item, operator)
    record = reverse("admin:orders_credentialaccesslog_change", args=[page.pk])
    others = Permission.objects.exclude(codename__endswith="_credentialaccesslog")
    colleagues = {
        403: colleague("09120000101", *others.values_list("codename", flat=True)),
        200: colleague("09120000102", "view_credentialaccesslog"),
    }
    for status, user in [*colleagues.items(), (200, operator)]:
        client.force_login(user)
        assert client.get(reverse(LIST)).status_code == status
        assert client.get(record).status_code == status
        menu = client.get(reverse("admin:index")).content.decode()
        assert (f'href="{reverse(LIST)}"' in menu) == (status == 200)
    # Nobody writes in it, the owner included.
    assert client.get(reverse("admin:orders_credentialaccesslog_add")).status_code == 403
    assert client.post(record, {"target": "customer_input"}).status_code == 403
    gone = reverse("admin:orders_credentialaccesslog_delete", args=[page.pk])
    assert client.post(gone, {"post": "yes"}).status_code == 403
    assert CredentialAccessLog.objects.filter(pk=page.pk, target="delivery").exists()


def test_it_says_who_opened_what_from_where_and_never_what_was_in_it(client, operator, item):
    client.force_login(operator)
    first = opened(item, operator, at=THURSDAY)
    last = opened(item, colleague("09120000103"), target="customer_input", ip=None)
    assert rows(client) == [last.pk, first.pk], "the newest first"
    pages = [
        client.get(address).content.decode()
        for address in (
            reverse(LIST),
            reverse("admin:orders_credentialaccesslog_change", args=[first.pk]),
        )
    ]
    for page in pages:
        for fact in (
            "۳ دی ۱۴۰۵، ۲۳:۴۵",
            "operator@example.test",
            "سرویس نمونه",
            "یک ماهه",
            "اطلاعات تحویل",
            "198.51.100.7",
        ):
            assert fact in page, fact
        assert VALUE not in page and NOTE not in page
    order = reverse("admin:orders_order_change", args=[item.order_id])
    assert f'href="{order}?return_to=' in pages[0]
    # Who may not open orders reads the order's number without a link that would refuse them.
    client.force_login(colleague("09120000104", "view_credentialaccesslog"))
    page = client.get(reverse(LIST)).content.decode()
    assert "سرویس نمونه" in page and order not in page


def test_a_customer_who_opened_their_own_is_not_in_it(client, operator, buyer, item):
    client.force_login(operator)
    opened(item, buyer, source="customer")
    assert rows(client) == []
    page = client.get(reverse(LIST))
    assert not page.context["cl"].has_filters, "and no filter offers a customer or their day"


def test_it_is_narrowed_to_a_colleague_and_to_a_day_of_tehran(client, operator, item):
    client.force_login(operator)
    other = colleague("09120000105")
    late, early, theirs = (
        opened(item, operator),
        opened(item, operator, at=THURSDAY),
        opened(item, other, at=THURSDAY),
    )
    page = client.get(reverse(LIST)).content.decode()
    for option in (
        f'<option value="{operator.pk}">operator@example.test</option>',
        '<option value="2026-12-25">جمعه ۴ دی ۱۴۰۵</option>',
        '<option value="2026-12-24">پنجشنبه ۳ دی ۱۴۰۵</option>',
    ):
        assert option in page, option
    assert rows(client, who=operator.pk) == [late.pk, early.pk]
    assert rows(client, day="2026-12-25") == [late.pk]
    assert rows(client, day="2026-12-24") == [theirs.pk, early.pk]
    assert rows(client, day="2026-12-24", who=other.pk) == [theirs.pk]
    for nothing in ({"day": "2026-12-20"}, {"day": "yesterday"}, {"who": "me"}):
        page = client.get(reverse(LIST), nothing)
        assert not page.context["cl"].result_list and "چیزی پیدا نکردیم" in page.content.decode()


def test_it_reads_no_encrypted_column_and_asks_no_more_for_more_rows(client, operator, item):
    client.force_login(operator)

    def queries() -> list[str]:
        with CaptureQueriesContext(connection) as asked:
            assert client.get(reverse(LIST)).status_code == 200
        return [query["sql"] for query in asked.captured_queries]

    opened(item, operator)
    few = queries()
    for _ in range(12):
        opened(item, operator)
    many = queries()
    assert len(many) == len(few)
    assert not [sql for sql in many if '"customer_input"' in sql]
