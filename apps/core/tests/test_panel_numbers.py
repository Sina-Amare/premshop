"""Customers' and colleagues' mobile numbers are for whoever may open their accounts. Everybody
else in the panel reads them half hidden, on every page and in both languages."""

from __future__ import annotations

import html
import re
from collections import Counter
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

import pytest
from django.conf import settings
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import PanelSignInEvent, User
from apps.core import sms_log
from apps.core.formatting import mask_phone, to_latin_digits
from apps.core.models import SmsAttempt
from apps.core.tests.test_query_growth import Shop
from apps.orders import holiday
from apps.orders.models import CredentialAccessLog, Order, OrderItem
from apps.orders.tests.conftest import encryption_keys as encryption_keys
from apps.orders.tests.conftest import many_orders as many_orders
from apps.payments.models import Refund
from apps.payments.services import (
    drop_unmatched_money,
    execute_refunds,
    list_unmatched_money,
    record_manual_payment,
    return_transfer,
    undo_payment,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("many_orders")]

OWNER, BUYER, STRANGER = "09121230001", "09123456789", "09354447788"
FULFILMENT = ("view_order", "change_order", "view_orderitem", "change_orderitem")
PAYMENTS = (*FULFILMENT, "view_payment", "add_payment", "view_refund", "change_refund")
COLLEAGUES = {
    "fulfilment": ("09127770002", FULFILMENT),
    "payments": ("09128880003", PAYMENTS),
    # Whatever else a colleague may be given, short of customers' accounts.
    "all but accounts": ("09129990004", None),
}
NUMBERS = (OWNER, BUYER, STRANGER, *(phone for phone, _ in COLLEAGUES.values()))


def colleague(phone: str, codenames: tuple[str, ...] | None) -> User:
    user = User.objects.create_user(phone=phone, is_staff=True)
    allowed = Permission.objects.exclude(content_type=ContentType.objects.get_for_model(User))
    if codenames is not None:
        allowed = allowed.filter(codename__in=codenames)
    user.user_permissions.set(allowed)
    return user


@pytest.fixture
def shop() -> Shop:
    """Orders of every kind, every account in them known by its number alone, and everything
    an account's name is printed beside: payments, transfers, a holiday, both histories."""
    shop = Shop()
    for user, phone in (
        (shop.operator, OWNER),
        (shop.buyer, BUYER),
        (User.objects.get(email__startswith="customer-"), STRANGER),
    ):
        user.phone, user.email = phone, ""
        user.save()
    refund = Refund.objects.first()
    assert refund is not None
    # Sent, returned by the bank, and sent again.
    for reference in ("transfer-98172", "transfer-98173"):
        execute_refunds(
            order_id=refund.order_item.order_id,
            refund_ids=[refund.pk],
            actor=shop.operator,
            amount=refund.amount,
            destination_kind="card",
            destination_last4="6037",
            bank_ref=reference,
            executed_at=timezone.now(),
        )
        if reference == "transfer-98172":
            last = refund.order_item.events.latest("pk")
            return_transfer(
                refund_id=refund.pk,
                actor=shop.operator,
                returned_on=timezone.localdate(),
                expected_event_id=last.pk,
            )
    # A payment recorded by mistake, and money that is no order's: open, and closed.
    mistaken = shop.unpaid
    payment = record_manual_payment(
        order_id=mistaken.pk, actor=shop.operator, amount=mistaken.total_amount, bank_ref="IN-1"
    )
    undo_payment(payment_id=payment.pk, actor=shop.operator, reason="سفارش دیگری بود.")
    for order_id in (mistaken.pk, None):
        row = list_unmatched_money(
            actor=shop.operator,
            amount=Decimal(10_000),
            bank_ref=f"IN-2-{order_id}",
            arrived_on=timezone.localdate(),
            order_id=order_id,
        )
    drop_unmatched_money(money_id=row.pk, actor=shop.operator, reason="این پول نرسیده بود.")
    opened = holiday.start(actor=shop.operator, expected_latest=None)
    holiday.end(actor=shop.operator, expected_open=opened.pk)
    for name, (phone, codenames) in COLLEAGUES.items():
        staff = colleague(phone, codenames)
        PanelSignInEvent.objects.create(user=staff, outcome="signed_in", ip="198.51.100.7")
        # What an earlier release wrote in the history, with the number in the record's name.
        LogEntry.objects.create(
            user=staff,
            content_type=ContentType.objects.get_for_model(User),
            object_id=str(shop.buyer.pk),
            object_repr=BUYER,
            action_flag=CHANGE,
            change_message="[]",
        )
        assert name
    for order in Order.objects.all():
        LogEntry.objects.create(
            user=shop.operator,
            content_type=ContentType.objects.get_for_model(Order),
            object_id=str(order.pk),
            object_repr=str(order),
            action_flag=CHANGE,
            change_message='[{"changed": {"fields": []}}]',
        )
    for item in OrderItem.objects.all():
        CredentialAccessLog.objects.create(order_item=item, user=shop.operator, target="delivery")
    SmsAttempt.objects.create(
        kind="login_code",
        mode="bulk",
        recipient_hash=sms_log.phone_fingerprint(BUYER),
        status="accepted",
    )
    return shop


def numbers_in(body: str) -> list[str]:
    """The seeded numbers a page holds, in Persian, Arabic or Latin digits, with or without
    the leading zero or the country's code."""
    text = to_latin_digits(html.unescape(body))
    return [phone for phone in NUMBERS if phone[1:] in re.sub(r"(?<=\d)[ \-](?=\d)", "", text)]


def crawl(client: Client, start: str) -> dict[str, str]:
    """Every page of the panel its own links lead to, by address."""
    root, seen, waiting = reverse("admin:index"), {}, [start]
    looks = Counter[str]()
    while waiting:
        url = waiting.pop(0)
        path = url.partition("?")[0]
        # A report leads to the month before it without end: thirty looks at one page do.
        if url in seen or looks[path] == 30:
            continue
        looks[path] += 1
        response = client.get(url, follow=True)
        if response.status_code != 200 or response.streaming:
            seen[url] = ""
            continue
        seen[url] = body = response.content.decode()
        here = response.redirect_chain[-1][0] if response.redirect_chain else url
        for link in re.findall(r'\s(?:href|action|data-href)="([^"]+)"', body):
            parts = urlsplit(urljoin(here, html.unescape(link)))
            # The same rows in another order, and the same page with its way back, are one page.
            query = "&".join(
                part
                for part in parts.query.split("&")
                if part and not part.startswith(("o=", "return_to=", "_changelist_filters="))
            )
            url = parts.path + (f"?{query}" if query else "")
            if parts.path.startswith(root) and "logout" not in parts.path:
                waiting.append(url)
    return seen


@pytest.mark.parametrize("language", ["fa", "en"])
@pytest.mark.parametrize("who", COLLEAGUES)
def test_no_page_of_the_panel_shows_a_colleague_a_full_number(shop, who, language):
    client = Client()
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
    client.force_login(User.objects.get(phone=COLLEAGUES[who][0]))
    pages = crawl(client, reverse("admin:index"))
    for order in Order.objects.prefetch_related("items"):
        pages[f"order {order.pk}"] = client.get(
            reverse("admin:orders_order_change", args=[order.pk])
        ).content.decode()
        pages[f"lookup {order.pk}"] = client.post(
            reverse("admin:orders_order_support_lookup"),
            {"support_token": order.support_identifier.support_token},
        ).content.decode()
        for item in order.items.all():
            for target in ("customer_input", "claim_detail", "delivery"):
                url = reverse(f"admin:orders_order_reveal_{target}", args=[order.pk, item.pk])
                pages[f"POST {url}"] = client.post(url, follow=True).content.decode()
            url = reverse("admin:orders_order_deliver", args=[order.pk, item.pk])
            pages[f"POST {url}"] = client.post(url, {"step": "review"}).content.decode()
        url = reverse("admin:orders_order_record_manual_payment", args=[order.pk])
        pages[f"POST {url}"] = client.post(url, {}, follow=True).content.decode()
    for phone in NUMBERS:
        url = f"{reverse('admin:search')}?s={phone[-6:]}"
        pages[url] = client.get(url).content.decode()

    shown = {url: found for url, body in pages.items() if (found := numbers_in(body))}

    assert not shown
    read = "".join(to_latin_digits(body) for body in pages.values())
    assert to_latin_digits(mask_phone(BUYER)) in read, "positive control: the buyer is named"
    assert len(pages) > 60 and sum(map(bool, pages.values())) > 40, "positive control: it crawled"


def test_whoever_may_open_accounts_reads_the_numbers(shop):
    reader = colleague("09121110009", FULFILMENT)
    reader.user_permissions.add(Permission.objects.get(codename="view_user"))
    client = Client()
    for staff in (shop.operator, reader):
        client.force_login(staff)
        page = client.get(reverse("admin:orders_order_change", args=[shop.order.pk]))
        assert BUYER in numbers_in(page.content.decode())


@pytest.fixture
def signed_in(shop):
    client = Client()
    client.force_login(User.objects.get(phone=COLLEAGUES["all but accounts"][0]))
    return client


def test_a_number_finds_nothing_for_whoever_reads_it_half_hidden(shop, signed_in):
    """Eight of its eleven digits are on the page: a search that answered to the whole number
    would give away the other three in a thousand tries."""
    owner = Client()
    owner.force_login(shop.operator)
    lists = {
        reverse("admin:orders_order_changelist") + "?tab=all&": BUYER,
        reverse("admin:payments_payment_changelist") + "?": BUYER,
        reverse("admin:accounts_panelsigninevent_changelist") + "?": COLLEAGUES["payments"][0],
    }
    for url, phone in lists.items():
        found = owner.get(f"{url}q={phone}").context["cl"].result_count
        assert found, f"positive control: the owner finds it in {url}"
        for typed in (phone, phone[-4:], phone[1:]):
            assert signed_in.get(f"{url}q={typed}").context["cl"].result_count == 0, (url, typed)
    # The log of text messages is searched by a number and nothing else.
    log = reverse("admin:core_smsattempt_changelist")
    assert owner.get(owner.post(log, {"recipient": BUYER}).url).context["cl"].result_count == 1
    assert signed_in.post(log, {"recipient": BUYER}).status_code == 403
    page = signed_in.get(log)
    assert page.context["cl"].result_count == 1 and 'name="recipient"' not in page.content.decode()


@pytest.mark.parametrize(
    ("page", "lookup"),
    [
        ("orders_order", "user__phone__startswith"),
        ("orders_order", "placement_phone__startswith"),
        ("payments_payment", "order__user__phone__startswith"),
        ("payments_payment", "order__placement_phone__startswith"),
        ("accounts_panelsigninevent", "user__phone__startswith"),
    ],
)
def test_no_list_is_narrowed_by_a_number_in_its_address(signed_in, page, lookup):
    answer = signed_in.get(reverse(f"admin:{page}_changelist"), {lookup: "0912"})
    assert answer.status_code == 400


def test_the_panel_offers_a_search_by_number_only_to_whoever_it_answers(shop, signed_in):
    owner = Client()
    owner.force_login(shop.operator)
    pages = (
        reverse("admin:orders_order_changelist") + "?tab=all&q=nothing-like-this",
        reverse("admin:orders_order_support_lookup"),
        reverse("admin:search") + "?s=nothing-like-this",
    )
    for url in pages:
        assert "شماره‌ی موبایل" in owner.get(url).content.decode(), url
        assert "شماره‌ی موبایل" not in signed_in.get(url).content.decode(), url
