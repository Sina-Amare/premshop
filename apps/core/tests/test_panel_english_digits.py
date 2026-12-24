"""The English panel writes every number with Latin digits, dates and times included,
and the Persian panel keeps its Persian ones.

Operator-typed text is kept free of Persian digits in the fixtures, so any Persian digit
on a page is a number the code formatted."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import jdatetime
import pytest
from django.conf import settings
from django.contrib import admin
from django.urls import reverse
from django.utils import timezone, translation

from apps.catalog import supplier_feed, supplier_watch
from apps.catalog.models import Plan, SupplierItem, SupplierSnapshot
from apps.core import formatting
from apps.core.models import MailAttempt, SmsAttempt
from apps.orders import holiday
from apps.orders.models import DiscountCode, Holiday, Review
from apps.orders.services import OrderLine
from apps.orders.tests.conftest import buyer as buyer
from apps.orders.tests.conftest import encryption_keys as encryption_keys
from apps.orders.tests.conftest import plan as plan
from apps.orders.tests.test_delivery import deliver, queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_input_clock import purchase
from apps.orders.tests.test_lifecycle_concurrency import separate_plan
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.orders.tests.test_queue_admin import make_order
from apps.orders.tests.test_replacement import claim
from apps.payments.models import Refund
from apps.payments.tests.test_refund_execution import execute

pytestmark = pytest.mark.django_db

PERSIAN_DIGIT = re.compile("[۰-۹]")
# What the code writes around a number or between two names. A name the shop typed has none here.
PERSIAN_SIGN = re.compile(r"[،٪]|سفارش [0-9۰-۹]|نظر [0-9۰-۹]")
# What the operator typed (a page's text in its editor) is theirs, whatever digits it holds.
NOT_FORMATTED = re.compile(r"<(script|style|textarea)\b.*?</\1>", re.S)


def shown(client, url: str, language: str, **query: str) -> str:
    """A panel page as the operator reads it, without scripts, styles or typed text."""
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
    response = client.get(url, query)
    assert response.status_code == 200, (url, response.status_code)
    return NOT_FORMATTED.sub("", response.content.decode())


def persian_digits_in(body: str) -> list[str]:
    """Each run of Persian digits with a few words around it, to name what leaked."""
    return [
        body[max(0, hit.start() - 40) : hit.end() + 20].replace("\n", " ")
        for hit in re.finditer("[۰-۹][۰-۹٬,:/.]*", body)
    ]


@pytest.fixture
def shop(client, buyer, plan, operator) -> SimpleNamespace:
    """Every kind of figure the panel shows: money, counts, a running offer, a code with
    uses, a refund owed and one sent, a claim, a review, a holiday, a delivered item."""
    client.force_login(operator)
    now = timezone.now()
    # A holiday that is over, before any item exists: ending one writes Persian notes into
    # the items it held, and those are stored text.
    over = holiday.start(actor=operator, expected_latest=None)
    holiday.end(actor=operator, expected_open=over.pk)
    Holiday.objects.filter(pk=over.pk).update(started_at=now - timedelta(hours=26))

    def put_on_sale():
        # The order helpers save their stale copy of the plan, so the offer is set again last.
        Plan.objects.filter(pk=plan.pk).update(
            promo_price=150000,
            promo_starts_at=now - timedelta(days=1),
            promo_ends_at=now + timedelta(hours=30),
            stock_quantity=7,
        )

    put_on_sale()
    sold_out = separate_plan(plan)
    Plan.objects.filter(pk=sold_out.pk).update(is_available=False, stock_quantity=0)
    DiscountCode.objects.create(code="SAVE", kind="percent", value=20, max_uses=200)
    buyer.phone = "09123334455"
    buyer.save()

    paid, items = paid_order(buyer, operator, [OrderLine(plan, 2)], "SAVE")
    deliver(items[0], operator)
    owed_order, owed_items = paid_order(buyer, operator, [OrderLine(plan, 1)])
    cancel(owed_items[0], operator)
    sent_order, sent_items = paid_order(buyer, operator, [OrderLine(plan, 1)])
    cancel(sent_items[0], operator)
    execute(sent_order, list(Refund.objects.filter(order_item__order=sent_order)), operator)
    waiting_order, _ = purchase(buyer, plan, operator)
    claimed_order, claimed = queued(buyer, plan, operator)
    deliver(claimed, operator)
    claimed.refresh_from_db()
    claim(claimed, operator)
    delivered = make_order(buyer, plan, "DELIVERED", delivered_at=now)
    Review.objects.create(
        order_item=delivered.items.get(), rating=4, text="خوب بود", status=Review.Status.PENDING
    )
    due = make_order(buyer, plan, due_at=now + timedelta(hours=5))
    make_order(buyer, plan, due_at=now + timedelta(days=3, hours=5))
    MailAttempt.objects.create(
        template="sign_in_code", recipient_hash="0" * 64, status="accepted", smtp_code=250
    )
    SmsAttempt.objects.create(
        kind=SmsAttempt.Kind.LOGIN_CODE,
        mode=SmsAttempt.Mode.BULK,
        recipient_hash="1" * 64,
        status=SmsAttempt.Status.ACCEPTED,
        delivery_state=SmsAttempt.DeliveryState.DELIVERED,
        http_status=200,
        provider_status=1,
        message_id=42001,
        cost=1,
    )
    make_order(buyer, plan, due_at=now - timedelta(hours=3))
    unpaid = make_order(buyer, plan, "PENDING_PAYMENT")
    put_on_sale()
    holiday.start(actor=operator, expected_latest=over.pk)
    SupplierSnapshot.objects.create(
        key="primary",
        usdt_rate_toman=50,
        currency="USD",
        item_count=2,
        fetched_at=now,
        items=[
            {
                "product_id": "sup-29",
                "source_index": 0,
                "name": "ChatGPT Plus 1 Month (28D warranty)",
                "description": "English supplier text stays verbatim.",
                "product_type": "account",
                "price_amount": "0.29",
                "price_currency": "USD",
                "stock_status": "in_stock",
                "available": 12,
                "sold": 100,
                "promotions": [],
                "purchase_requirements": {},
            },
            {
                "product_id": "sup-01",
                "source_index": 1,
                "name": "Mini Access 1 Day (No Warranty)",
                "description": "",
                "product_type": "slot",
                "price_amount": "0.005",
                "price_currency": "USD",
                "stock_status": "manual",
                "available": None,
                "sold": 3,
                "promotions": [],
                "purchase_requirements": {"customer_email": True},
            },
        ],
    )
    # The rows of the offers list, one of them supplying a plan, so its figures are read too.
    supplier_feed.reconcile_legacy_snapshots_if_needed()
    supplier_watch.add_plan_link(plan.pk, SupplierItem.objects.get(product_id="sup-29").pk)
    return SimpleNamespace(
        paid=paid,
        delivered_item=items[0],
        owed=owed_order,
        sent=sent_order,
        waiting=waiting_order,
        claimed=claimed_order,
        claimed_item=claimed,
        unpaid=unpaid,
        due=due,
        queued_item=items[1],
        plan=plan,
        buyer=buyer,
    )


def order_pages(shop) -> list[tuple[str, dict[str, str]]]:
    changelist = reverse("admin:orders_order_changelist")
    tabs = ["queued", "waiting", "claims", "unpaid", "renewals", "refunds", "all"]
    pages = [(changelist, {"tab": tab}) for tab in tabs]
    pages += [(changelist, {"tab": "all", "q": str(shop.paid.order_number)})]
    for order in (shop.paid, shop.owed, shop.sent, shop.waiting, shop.claimed, shop.unpaid):
        pages.append((reverse("admin:orders_order_change", args=[order.pk]), {}))
        pages.append((reverse("admin:orders_order_history", args=[order.pk]), {}))
    pages += [
        (reverse("admin:orders_order_deliver", args=[shop.paid.pk, shop.queued_item.pk]), {}),
        (reverse("admin:orders_order_record_manual_payment", args=[shop.unpaid.pk]), {}),
        (reverse("admin:orders_order_execute_refunds", args=[shop.owed.pk]), {}),
        (reverse("admin:orders_order_reconciliation"), {}),
        (reverse("admin:orders_order_report"), {}),
        (reverse("admin:orders_order_holiday"), {}),
        (reverse("admin:orders_order_support_lookup"), {}),
    ]
    return pages


def every_page(shop) -> list[tuple[str, dict[str, str]]]:
    """The home page, the orders' own pages, and the list and first change page of every
    registered model, so a model nobody listed here is still read."""
    pages = [
        (reverse("admin:index"), {}),
        (reverse("admin:catalog_product_supplier"), {}),
        (reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"}), {}),
        (reverse("admin:catalog_product_supplier_offers"), {}),
        (reverse("admin:catalog_product_supplier_offers"), {"plan": str(shop.plan.pk), "q": ""}),
        *(
            (reverse("admin:catalog_product_supplier_offer", args=[pk]), {})
            for pk in SupplierItem.objects.values_list("pk", flat=True)
        ),
        (reverse("admin:notifications_messaging_status"), {}),
    ] + order_pages(shop)
    for model in sorted(admin.site._registry, key=lambda m: m._meta.label):
        label = f"{model._meta.app_label}_{model._meta.model_name}"
        pages.append((reverse(f"admin:{label}_changelist"), {}))
        first = model._default_manager.order_by("pk").first()
        if first is not None:
            pages.append((reverse(f"admin:{label}_change", args=[first.pk]), {}))
    return pages


def test_no_english_panel_page_carries_a_persian_digit(client, shop):
    found = []
    for url, query in every_page(shop):
        leaks = persian_digits_in(shown(client, url, "en", **query))
        if leaks:
            found.append(f"{url} {query or ''}: {len(leaks)} Persian digit runs, e.g. {leaks[0]!r}")
    if found:
        pytest.fail("Persian digits in the English panel:\n" + "\n".join(found), pytrace=False)


def test_no_english_panel_page_carries_a_persian_comma_percent_or_record_name(client, shop):
    """«Order 1002، product 1» and the crumb «سفارش 1002» stood on English pages."""
    found = []
    for url, query in every_page(shop):
        # An example of the shop's own words is quoted in its own direction, and stays Persian.
        body = re.sub("\u2068[^\u2069]*\u2069", "", shown(client, url, "en", **query))
        for hit in PERSIAN_SIGN.finditer(body):
            found.append(
                f"{url} {query or ''}: {body[max(0, hit.start() - 50) : hit.end() + 20]!r}"
            )
    assert not found, "\n".join(found[:20])


def test_the_persian_panel_keeps_its_persian_digits_and_words(client, shop):
    order_page = reverse("admin:orders_order_change", args=[shop.paid.pk])
    pages = {
        reverse("admin:orders_order_changelist"): {"tab": "all"},
        order_page: {},
        reverse("admin:orders_discountcode_changelist"): {},
        reverse("admin:catalog_plan_changelist"): {},
        reverse("admin:index"): {},
        reverse("admin:orders_order_report"): {},
        reverse("admin:orders_order_holiday"): {},
        reverse("admin:orders_order_support_lookup"): {},
        reverse("admin:accounts_user_changelist"): {},
        reverse("admin:catalog_product_supplier"): {},
        reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"}): {},
        reverse("admin:catalog_product_supplier_offers"): {},
        reverse("admin:notifications_messaging_status"): {},
        reverse("admin:core_smsattempt_changelist"): {},
    }
    for url, query in pages.items():
        assert persian_digits_in(shown(client, url, "fa", **query)), url
    body = shown(client, order_page, "fa")
    assert formatting.format_toman(shop.paid.total_amount) in body
    assert formatting.format_jalali(shop.paid.created_at) in body
    assert formatting.to_persian_digits(shop.paid.order_number) in body
    plans = shown(client, reverse("admin:catalog_plan_changelist"), "fa")
    assert re.search(r"[۰-۹]+ روز و [۰-۹]+ ساعت", plans)


def test_the_english_panel_writes_the_same_figures_in_latin_digits(client, shop):
    body = shown(client, reverse("admin:orders_order_change", args=[shop.paid.pk]), "en")
    assert f"{shop.paid.order_number}" in body
    assert "240,000 toman" in body, "two plans at the offer price, less a fifth"
    assert re.search(r"\b\d{1,2} (Azar|Dey|Bahman|Esfand|Aban) 14\d\d, \d\d:\d\d", body)
    codes = shown(client, reverse("admin:orders_discountcode_changelist"), "en")
    assert "20 percent" in codes and re.search(r">\s*1 \w+ 200 \w+\s*<", codes)
    plans = shown(client, reverse("admin:catalog_plan_changelist"), "en")
    assert re.search(r"\b\d+ d \d+ h\b", plans), "the offer's time left, days and hours"
    holiday_page = shown(client, reverse("admin:orders_order_holiday"), "en")
    assert re.search(r"\b1 d 2 h\b", holiday_page), "the length of the holiday that ended"
    supplier_dir = shown(client, reverse("admin:catalog_product_supplier"), "en")
    assert "Supplier directory" in supplier_dir
    supplier_page = shown(
        client,
        reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"}),
        "en",
    )
    assert "15 toman" in supplier_page
    assert "0 toman" in supplier_page
    offer = SupplierItem.objects.get(product_id="sup-29")
    offer_page = shown(
        client, reverse("admin:catalog_product_supplier_offer", args=[offer.pk]), "en"
    )
    assert "15 toman" in offer_page
    assert "English supplier text stays verbatim." in offer_page


def test_a_message_the_panel_shows_after_an_action_counts_in_latin_digits(client, shop):
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    page = client.post(
        reverse("admin:catalog_plan_changelist"),
        {"action": "confirm_prices", "_selected_action": [shop.plan.pk]},
        follow=True,
    ).content.decode()
    assert "Plans with a confirmed price: 1." in NOT_FORMATTED.sub("", page)
    assert not persian_digits_in(NOT_FORMATTED.sub("", page))


MOMENT = datetime(2026, 12, 6, 12, 5, tzinfo=ZoneInfo("Asia/Tehran"))  # 15 Azar 1405


def test_the_panel_helpers_follow_the_panel_language():
    with translation.override("fa"):
        assert formatting.panel_jalali(MOMENT) == "۱۵ آذر ۱۴۰۵"
        assert formatting.panel_jalali(MOMENT, with_month_name=False) == "۱۴۰۵/۰۹/۱۵"
        assert formatting.panel_moment(MOMENT) == "۱۵ آذر ۱۴۰۵، ۱۲:۰۵"
        assert formatting.panel_moment(MOMENT, seconds=True) == "۱۵ آذر ۱۴۰۵، ۱۲:۰۵:۰۰"
        assert formatting.panel_toman(200000) == "۲۰۰,۰۰۰ تومان"
        # «رایگان» is what the shop calls a price; here it stood for a cost nobody had written.
        assert formatting.panel_toman(0) == "۰ تومان"
        assert formatting.panel_toman(0, with_unit=False) == "۰"
        assert formatting.format_countdown(3 * 86400 + 5 * 3600 + 59) == "۳ روز و ۵ ساعت"
        assert formatting.format_countdown(3 * 86400) == "۳ روز"
        assert formatting.format_countdown(3725) == "۰۱:۰۲:۰۵"
        assert formatting.panel_join(["الف", "ب"]) == "الف، ب"
        assert formatting.panel_percent(formatting.to_panel_digits(30)) == "۳۰٪"
    with translation.override("en"):
        assert formatting.panel_jalali(MOMENT) == "15 Azar 1405"
        assert formatting.panel_jalali(MOMENT, with_month_name=False) == "1405/09/15"
        assert formatting.panel_moment(MOMENT) == "15 Azar 1405, 12:05"
        assert formatting.panel_moment(MOMENT, seconds=True) == "15 Azar 1405, 12:05:00"
        assert formatting.panel_toman(200000) == "200,000 toman"
        assert formatting.panel_toman(200000, with_unit=False) == "200,000"
        assert formatting.panel_toman(0) == "0 toman"
        assert formatting.format_countdown(3 * 86400 + 5 * 3600 + 59) == "3 d 5 h"
        assert formatting.format_countdown(3 * 86400) == "3 d"
        assert formatting.format_countdown(3725) == "01:02:05"
        assert formatting.panel_join(["a", "b"]) == "a, b"
        assert formatting.panel_noun("Discount code") == "discount code"
        assert formatting.panel_noun("SMS send record") == "SMS send record"
        assert formatting.panel_percent(formatting.to_panel_digits(30)) == "30%"
        assert formatting.to_panel_digits("۱۲") == "۱۲", "text is passed through, never converted"


def test_every_jalali_month_has_its_english_name():
    names = []
    with translation.override("en"):
        for month in range(1, 13):
            gregorian = jdatetime.date(1405, month, 1).togregorian()
            names.append(formatting.panel_jalali(gregorian).split()[1])
    assert names == list(formatting.JALALI_MONTHS_EN)
    assert names[8] == "Azar" and len(set(names)) == 12


def test_the_shared_helpers_stay_persian_whatever_the_panel_language():
    """Customer pages, emails, Telegram and SMS call these while a panel request may be
    in English, so they are not the panel's."""
    with translation.override("en"):
        assert formatting.format_toman(200000) == "۲۰۰,۰۰۰ تومان"
        assert formatting.format_jalali(MOMENT) == "۱۵ آذر ۱۴۰۵"
        assert formatting.format_clock(3725) == "۰۱:۰۲:۰۵"
        assert formatting.format_offer_clock(86400 + 3725) == "۱ روز و ۰۱:۰۲:۰۵"
        assert formatting.to_persian_digits(120) == "۱۲۰"


def test_a_text_in_the_other_language_gets_a_direction_of_its_own():
    """An English review ended with its full stop in front, and so did a Persian one in English."""
    from apps.core.templatetags.fa import text_direction

    # A Persian text that opens with a Latin name is still a Persian text.
    english, persian = "Great service.", "ChatGPT Plus خوب کار کرد."
    with translation.override("fa"):
        assert (text_direction(english), text_direction(persian)) == (' dir="ltr"', "")
        assert text_direction("۵ / 5") == ""
    with translation.override("en"):
        assert (text_direction(english), text_direction(persian)) == ("", ' dir="rtl"')


def test_a_date_beside_english_words_is_isolated_left_to_right_and_beside_persian_right_to_left():
    from apps.core.templatetags import fa

    with translation.override("fa"):
        assert fa.panel_date(MOMENT) == '<bdi dir="rtl">۱۵ آذر ۱۴۰۵</bdi>'
        assert fa.panel_when(MOMENT) == '<bdi dir="rtl">۱۵ آذر ۱۴۰۵، ۱۲:۰۵</bdi>'
    with translation.override("en"):
        assert fa.panel_date(MOMENT) == "<bdi>15 Azar 1405</bdi>"
        assert fa.panel_when(MOMENT) == "<bdi>15 Azar 1405, 12:05</bdi>"
        assert fa.panel_moment(MOMENT, "s") == "15 Azar 1405, 12:05:00"
        assert fa.panel_toman(None) == fa.panel_jalali(None) == fa.panel_moment(None) == ""
