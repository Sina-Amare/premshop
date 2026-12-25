"""Finding things in the panel without scrolling."""

import json
import re

import pytest
from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import User
from apps.core.formatting import to_persian_digits
from apps.notifications.models import Notification
from apps.orders.services import OrderLine, place_order

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator(client):
    user = User.objects.create_superuser("finder@example.test")
    client.force_login(user)
    return user


def test_discount_products_are_picked_from_a_searchable_list(client, operator):
    body = client.get(reverse("admin:orders_discountcode_add")).content.decode()
    assert 'class="selectfilter"' in body and 'data-field-name="' in body


def test_notifications_are_found_by_order_number_or_recipient(client, operator, buyer, plan):
    other = User.objects.create_user("other@example.test")
    notes = {}
    for user in (buyer, other):
        order = place_order(user=user, lines=[OrderLine(plan, 1)])
        notes[user] = Notification.objects.create(
            order=order,
            dedupe_key=f"finder-{user.pk}",
            recipient=user.email,
            subject="s",
            text_body="t",
            html_body="h",
        )
    url = reverse("admin:notifications_notification_changelist")
    for term in (to_persian_digits(notes[buyer].order.order_number), buyer.email):
        found = list(client.get(url, {"q": term}).context["cl"].result_list)
        assert found == [notes[buyer]], term


def test_the_product_picker_speaks_persian(client, operator):
    catalog = client.get(reverse("admin:jsi18n")).content.decode()
    # The catalog is JSON inside JavaScript, so its Persian arrives escaped.
    assert json.dumps("Choose all %s") + ": " + json.dumps("افزودن همه‌ی %s") in catalog


def _staff_with(*codenames: str) -> User:
    user = User.objects.create_user(phone="09123334455", is_staff=True)
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    return user


def test_order_search_uses_historical_snapshot_and_counts_multi_match_order_once(
    client, operator, buyer, plan
):
    from decimal import Decimal

    from apps.orders.models import OrderItem
    from apps.payments.models import Payment

    plan.product.name = "Old Snapshot Product"
    plan.product.save(update_fields=["name"])
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    first_item = order.items.get()
    first_item.status = OrderItem.Status.QUEUED
    first_item.save(update_fields=["status"])
    # Second matching item on the same order.
    second_item = OrderItem.objects.get(pk=first_item.pk)
    second_item.pk = None
    second_item.save()
    # Two payment attempts sharing a reference prefix on the same order.
    Payment.objects.create(
        order=order,
        method=Payment.Method.MANUAL,
        status=Payment.Status.FAILED,
        amount=order.total_amount,
        bank_ref="MULTIREF-01",
        matched_by=operator,
    )
    Payment.objects.create(
        order=order,
        method=Payment.Method.MANUAL,
        status=Payment.Status.VERIFIED,
        amount=order.total_amount,
        bank_ref="MULTIREF-02",
        matched_by=operator,
        verified_at=order.created_at,
    )
    # Rename live product after purchase: search must match the historical snapshot only.
    plan.product.name = "Renamed Live Product"
    plan.product.save(update_fields=["name"])

    url = reverse("admin:orders_order_changelist")
    snap_resp = client.get(url, {"q": "Old Snapshot Product"})
    assert list(snap_resp.context["cl"].result_list) == [order]
    assert snap_resp.context["queue_counts"]["queued"] == 1

    live_resp = client.get(url, {"q": "Renamed Live Product"})
    assert list(live_resp.context["cl"].result_list) == []
    assert live_resp.context["queue_counts"]["queued"] == 0

    ref_resp = client.get(url, {"q": "MULTIREF"})
    assert list(ref_resp.context["cl"].result_list) == [order]
    assert ref_resp.context["queue_counts"]["queued"] == 1
    assert Decimal(order.total_amount) > 0


def _paid_with_ref(buyer, operator, plan, bank_ref: str):
    from apps.payments.services import record_manual_payment

    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref=bank_ref
    )
    return order, list(order.items.order_by("pk"))


def test_order_search_enforces_payment_refund_customer_permissions_and_excludes_support_token(
    client, operator, buyer, plan
):
    from apps.orders.models import OrderSupportIdentifier
    from apps.orders.tests.test_paid_cancellation import cancel
    from apps.payments.models import Refund
    from apps.payments.tests.test_refund_execution import execute

    buyer.phone = "09127778899"
    buyer.telegram_username = "tg_order_buyer"
    buyer.telegram_id = 555666777
    buyer.save(update_fields=["phone", "telegram_username", "telegram_id"])
    plan.input_type, plan.telegram_required = "none", False
    plan.save(update_fields=["input_type", "telegram_required"])

    order, (item,) = _paid_with_ref(buyer, operator, plan, "PAYREF-9876")
    cancel(item, operator)
    execute(
        order,
        list(Refund.objects.filter(order_item=item)),
        operator,
        bank_ref="REFUND-5432",
        destination_last4="4321",
    )
    token = OrderSupportIdentifier.objects.get(order=order).support_token
    url = reverse("admin:orders_order_changelist")

    # Even the owner cannot search support_token over GET.
    assert list(client.get(url, {"q": token, "tab": "all"}).context["cl"].result_list) == []
    # Owner finds payment ref, refund ref, last4, phone, email, and Telegram.
    for term in (
        "PAYREF-9876",
        "REFUND-5432",
        "4321",
        "09127778899",
        "@tg_order_buyer",
        "555666777",
    ):
        found = list(client.get(url, {"q": term, "tab": "all"}).context["cl"].result_list)
        assert found == [order], term

    # Staff with only orders.view_order cannot search payments, refunds, or customer fields.
    orders_only = _staff_with("view_order")
    client.force_login(orders_only)
    assert list(
        client.get(url, {"q": str(order.order_number), "tab": "all"}).context["cl"].result_list
    ) == [order]
    for forbidden in ("PAYREF-9876", "REFUND-5432", "4321", "09127778899", "@tg_order_buyer"):
        found = list(client.get(url, {"q": forbidden, "tab": "all"}).context["cl"].result_list)
        assert found == [], forbidden

    # Adding payments.view_payment unlocks bank_ref only.
    from django.contrib.auth.models import Permission

    orders_only.user_permissions.add(Permission.objects.get(codename="view_payment"))
    assert list(client.get(url, {"q": "PAYREF-9876", "tab": "all"}).context["cl"].result_list) == [
        order
    ]
    assert list(client.get(url, {"q": "REFUND-5432", "tab": "all"}).context["cl"].result_list) == []
    assert (
        list(client.get(url, {"q": "@tg_order_buyer", "tab": "all"}).context["cl"].result_list)
        == []
    )


def test_payment_admin_is_readonly_and_permission_scoped(client, operator, buyer, plan):
    from django.contrib.auth.models import Permission

    buyer.phone = "09126665544"
    buyer.telegram_username = "pay_buyer_tg"
    buyer.save(update_fields=["phone", "telegram_username"])
    order, _items = _paid_with_ref(buyer, operator, plan, "BANK-PERM-77")
    payment = order.payments.get()
    url = reverse("admin:payments_payment_changelist")

    pay_only = _staff_with("view_payment")
    client.force_login(pay_only)
    resp = client.get(url)
    assert resp.status_code == 200
    body = resp.content.decode()
    assert reverse("admin:orders_order_change", args=[order.pk]) not in body
    assert reverse("admin:accounts_user_change", args=[buyer.pk]) not in body
    assert buyer.phone not in body
    assert list(client.get(url, {"q": "BANK-PERM-77"}).context["cl"].result_list) == [payment]
    assert list(client.get(url, {"q": str(order.order_number)}).context["cl"].result_list) == [
        payment
    ]
    assert list(client.get(url, {"q": buyer.phone}).context["cl"].result_list) == []
    assert list(client.get(url, {"q": "@pay_buyer_tg"}).context["cl"].result_list) == []
    assert client.get(reverse("admin:payments_payment_add")).status_code == 403

    # With order and user view permissions, links and customer search open up.
    pay_only.user_permissions.add(
        Permission.objects.get(codename="view_order"),
        Permission.objects.get(codename="view_user"),
    )
    full_body = client.get(url).content.decode()
    assert reverse("admin:orders_order_change", args=[order.pk]) in full_body
    assert reverse("admin:accounts_user_change", args=[buyer.pk]) in full_body
    assert list(client.get(url, {"q": buyer.phone}).context["cl"].result_list) == [payment]
    assert list(client.get(url, {"q": "@pay_buyer_tg"}).context["cl"].result_list) == [payment]


def test_a_payments_own_page_names_its_order_and_keeps_to_the_accounts_rights(
    client, operator, buyer, plan
):
    order, _items = _paid_with_ref(buyer, operator, plan, "BANK-PAGE-31")
    page = reverse("admin:payments_payment_change", args=[order.payments.get().pk])
    leads = f'href="{reverse("admin:orders_order_change", args=[order.pk])}'
    title = f"پرداخت سفارش {to_persian_digits(str(order.order_number))}"

    client.force_login(operator)
    body = client.get(page).content.decode()
    assert f'<h2 id="payment-title">{title}</h2>' in body
    assert re.search(rf"<title>\s*{title} \|", body)
    assert "<strong>۲۰۰,۰۰۰ تومان</strong>" in body and "BANK-PAGE-31" in body
    assert leads in body and buyer.email in body
    assert f'<dt>ثبت‌کننده</dt><dd><bdi dir="ltr">{operator.email}</bdi></dd>' in body
    # Nothing on it can be saved, and nothing ever changes, so there is no log of changes.
    assert 'name="_save"' not in body and "/history/" not in body

    client.force_login(_staff_with("view_payment"))
    body = client.get(page).content.decode()
    assert title in body and "BANK-PAGE-31" in body
    assert leads not in body and buyer.email not in body and operator.email not in body


@pytest.mark.parametrize("typed", ["123456", "۱۲۳۴۵۶"])
@pytest.mark.parametrize("stored", ["TR-123456", "TR-۱۲۳۴۵۶"])
def test_a_bank_reference_is_found_whatever_digits_it_was_typed_in(
    client, operator, buyer, plan, monkeypatch, stored, typed
):
    from apps.orders.tests.test_paid_cancellation import cancel
    from apps.payments.models import Refund
    from apps.payments.tests.test_refund_execution import execute

    # As recorded before the digits were turned; an executed refund never changes afterwards.
    monkeypatch.setattr("apps.payments.services._bank_reference", str)
    paid, _ = _paid_with_ref(buyer, operator, plan, stored)
    refunded, (item,) = _paid_with_ref(buyer, operator, plan, "another")
    cancel(item, operator)
    execute(refunded, list(Refund.objects.all()), operator, bank_ref=stored)

    payments = client.get(reverse("admin:payments_payment_changelist"), {"q": typed})
    assert list(payments.context["cl"].result_list) == [paid.payments.get()]
    orders = client.get(reverse("admin:orders_order_changelist"), {"q": typed, "tab": "all"})
    assert set(orders.context["cl"].result_list) == {paid, refunded}


def test_user_admin_searches_telegram_username_and_id(client, operator):
    linked = User.objects.create_user(
        "linked@example.test",
        phone="09128881122",
        telegram_username="ali_premshop",
        telegram_id=998877665,
    )
    unlinked = User.objects.create_user("plain@example.test", phone="09128881133")
    url = reverse("admin:accounts_user_changelist")
    for term in ("@ali_premshop", "ali_premshop", "998877665", to_persian_digits(998877665)):
        assert list(client.get(url, {"q": term}).context["cl"].result_list) == [linked], term
    assert list(client.get(url, {"telegram": "yes"}).context["cl"].result_list) == [linked]
    assert unlinked in list(client.get(url, {"telegram": "no"}).context["cl"].result_list)


def test_palette_search_is_uncached_sql_limited_permission_checked_and_marks_private(
    client, operator, buyer, plan
):
    from decimal import Decimal

    from apps.catalog.models import Category, Product, SupplierItem, SupplierSnapshot
    from apps.core.admin_site import PALETTE_MODEL_LIMIT
    from apps.orders.models import OrderSupportIdentifier

    search_url = reverse("admin:search")
    # 1. Uncached: search before creating order, then immediately after.
    first_empty = client.get(search_url, {"s": "FRESH-REF-991"}).content.decode()
    assert "FRESH-REF-991" not in first_empty
    order, _items = _paid_with_ref(buyer, operator, plan, "FRESH-REF-991")
    payment = order.payments.get()
    fresh_hit = client.get(search_url, {"s": "FRESH-REF-991"}).content.decode()
    assert "FRESH-REF-991" in fresh_hit
    assert 'data-no-history="1"' in fresh_hit

    # 2. SQL limit per model.
    cat = Category.objects.create(name="ابزار", slug="tools-limit")
    for idx in range(PALETTE_MODEL_LIMIT + 4):
        Product.objects.create(category=cat, name=f"LimitProd {idx}", slug=f"limit-prod-{idx}")
    limited_resp = client.get(search_url, {"s": "LimitProd"})
    product_results = [
        item for item in limited_resp.context["results"] if "LimitProd" in item.title
    ]
    assert len(product_results) == PALETTE_MODEL_LIMIT

    # 3. Support token never matches over GET, but surfaces POST lookup shortcut.
    token = OrderSupportIdentifier.objects.get(order=order).support_token
    sup_body = client.get(search_url, {"s": token}).content.decode()
    assert reverse("admin:orders_order_support_lookup") in sup_body
    assert reverse("admin:orders_order_change", args=[order.pk]) not in sup_body

    # 4. Supplier offer shortcut is owner-only; payment-only staff gets payment link, not order link.
    snap = SupplierSnapshot.objects.create(key="palette_sup", display_name="Palette Sup")
    SupplierItem.objects.create(
        supplier=snap,
        product_id="PAL-ITEM-1",
        name="Palette Offer Alpha",
        price_amount=Decimal("4.50"),
        usd_equivalent_price=Decimal("4.50"),
    )
    assert "Palette Offer Alpha" in client.get(search_url, {"s": "Palette Offer"}).content.decode()

    pay_only = _staff_with("view_payment")
    client.force_login(pay_only)
    staff_pay = client.get(search_url, {"s": "FRESH-REF-991"}).content.decode()
    assert reverse("admin:payments_payment_change", args=[payment.pk]) in staff_pay
    assert reverse("admin:orders_order_change", args=[order.pk]) not in staff_pay
    assert (
        "Palette Offer Alpha" not in client.get(search_url, {"s": "Palette Offer"}).content.decode()
    )
    assert (
        reverse("admin:orders_order_support_lookup")
        not in client.get(search_url, {"s": "پشتیبانی"}).content.decode()
    )


def _palette(client, term):
    return client.get(reverse("admin:search"), {"s": term}).context["results"].object_list


@pytest.mark.parametrize("typed", ["ABCDEFGHJKMN", "abcd efgh jkmn", "2345 6789 2345"])
def test_the_search_knows_a_support_identifier_of_letters_or_digits_alone(client, operator, typed):
    """One in 36 has no digit; pasted into the search, it got «چیزی پیدا نکردیم»."""
    links = [found.link for found in _palette(client, typed)]
    assert reverse("admin:orders_order_support_lookup") in links


def _offers(count, **fields):
    from decimal import Decimal

    from apps.catalog.models import SupplierItem, SupplierSnapshot

    supplier, _made = SupplierSnapshot.objects.get_or_create(key="ranked", display_name="Ranked")
    return [
        SupplierItem.objects.create(
            supplier=supplier,
            product_id=f"R-{index}",
            price_amount=Decimal(index + 1),
            usd_equivalent_price=Decimal(index + 1),
            **({"name": f"ChatGPT offer {index}"} | fields),
        )
        for index in range(count)
    ]


def test_the_palette_puts_the_shops_own_things_before_the_suppliers_offers(
    client, operator, buyer, plan
):
    """«chatgpt» answered with the support lookup and six supplier offers, and the shop's own
    product stood below the fold."""
    from apps.catalog.models import Product

    _offers(5)
    plan.product.name = "ChatGPT Plus"
    plan.product.save(update_fields=["name"])
    Product.objects.create(category=plan.product.category, name="Codex ChatGPT", slug="codex")

    found = _palette(client, "chatgpt")
    links = [item.link for item in found]
    offers = f"{reverse('admin:catalog_product_supplier_offers')}?q="

    assert links[0] == reverse("admin:catalog_product_change", args=[plan.product_id])
    assert links[2] == reverse("admin:catalog_plan_change", args=[plan.pk])
    # Three offers, then the way to all of them, at the very end.
    assert [link.startswith(offers) for link in links] == [False] * (len(links) - 4) + [True] * 4
    assert links[-1] == f"{offers}chatgpt" and "chatgpt" in found[-1].title
    # A product's name is no support identifier.
    assert reverse("admin:orders_order_support_lookup") not in links


def test_the_palettes_offers_never_load_their_suppliers_heaviest_columns(client, operator):
    """Each offer brought its supplier's whole last answer and logo along."""
    _offers(2)
    with CaptureQueriesContext(connection) as queries:
        found = _palette(client, "chatgpt")
    # The supplier's name is isolated, so a Latin one does not reorder the Persian line.
    offer = "پیشنهاد تأمین‌کننده، \u2068Ranked\u2069"
    assert [item.description for item in found].count(offer) == 2
    loaded = [query["sql"] for query in queries if '"catalog_suppliersnapshot"' in query["sql"]]
    assert loaded
    for column in ("items", "avatar_data"):
        assert not any(f'"catalog_suppliersnapshot"."{column}"' in sql for sql in loaded)


def test_the_palettes_rows_read_like_the_rest_of_the_panel(client, operator, plan):
    """The panel's digits, its comma, and an icon on every row, so all names start on one line."""
    buyer = User.objects.create_user("palette@example.test", phone="09123334455")
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    found = _palette(client, "0912333")
    number = to_persian_digits(order.order_number)
    assert [item.title for item in found[:2]] == [f"#{number}، ۰۹۱۲۳۳۳۴۴۵۵", "۰۹۱۲۳۳۳۴۴۵۵"]
    # The number of the order comes first for whoever reads from the right.
    page = client.get(reverse("admin:search"), {"s": "0912333"}).content.decode()
    assert f'<bdi dir="rtl">#{number}، ۰۹۱۲۳۳۳۴۴۵۵</bdi>' in page
    assert all(item.icon for item in [*found, *_palette(client, plan.product.name)])


def test_a_whole_order_number_opens_the_list_whatever_else_holds_those_digits(
    client, operator, buyer, plan
):
    from apps.core.admin_site import PALETTE_MODEL_LIMIT

    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    number = str(order.order_number)
    # More customers with those digits in their addresses than the palette shows, all newer.
    for index in range(PALETTE_MODEL_LIMIT + 2):
        other = User.objects.create_user(f"buyer{number}-{index}@example.test")
        place_order(user=other, lines=[OrderLine(plan, 1)])
    _offers(2, name=f"Offer {number}")

    for term in (number, to_persian_digits(number), f"#{number}"):
        found = _palette(client, term)
        assert found[0].link == reverse("admin:orders_order_change", args=[order.pk]), term
        assert sum(item.link == found[0].link for item in found) == 1, "named once"


def test_the_palette_opens_a_page_by_its_name_however_it_is_typed(client, operator, plan):
    """«تامین و سود» found nothing, since the menu writes a hamza that people leave out, and a
    product that only mentions a page's name stood before the page."""
    from apps.catalog.models import Product

    Product.objects.create(category=plan.product.category, name="گزارش تعطیلی", slug="alike")
    for term, address in (
        ("تعطیلی", "admin:orders_order_holiday"),
        ("تأمین و سود", "admin:catalog_product_supplier_watch"),
        ("تامين و سود", "admin:catalog_product_supplier_watch"),
        ("پلن ها", "admin:catalog_plan_changelist"),
        ("گزارش", "admin:orders_order_report"),
        # What the page is called by somebody who does not know the menu.
        ("درآمد", "admin:orders_order_report"),
        ("داشبورد", "admin:index"),
        # «صفحه‌ی اصلی» is another name of the first page; this one begins with the word itself.
        ("صفحه", "admin:cms_page_changelist"),
        ("ایمیل", "admin:notifications_messaging_status"),
    ):
        assert _palette(client, term)[0].link == reverse(address), term
    # Letters from the middle of a word name nothing («ود» is inside «سود»), nor does an ending.
    for part in ("ود", "ات"):
        links = [item.link for item in _palette(client, part)]
        assert reverse("admin:catalog_product_supplier_watch") not in links, part

    helper = _staff_with("view_order")
    client.force_login(helper)
    links = [item.link for item in _palette(client, "تأمین و سود")]
    assert reverse("admin:catalog_product_supplier_watch") not in links, "owner only"


def test_the_support_lookup_leads_only_when_it_is_asked_for(client, operator, plan):
    lookup = reverse("admin:orders_order_support_lookup")
    assert _palette(client, "پشتیبانی")[0].link == lookup
    assert lookup in [item.link for item in _palette(client, "ABCD-2345-EFGH")]
    for name in ("netflix", "chatgpt", "spotify premium"):
        assert lookup not in [item.link for item in _palette(client, name)], name


def test_a_whole_address_finds_its_own_customer_only(client, operator, plan):
    """ali@example.test is inside vali@example.test, so the search brought both."""
    ali = User.objects.create_user("ali@example.test")
    vali = User.objects.create_user("vali@example.test")
    mine = place_order(user=ali, lines=[OrderLine(plan, 1)])
    other = place_order(user=vali, lines=[OrderLine(plan, 1)])
    url = reverse("admin:orders_order_changelist")

    def rows(term):
        response = client.get(url, {"tab": "all", "q": term})
        return set(response.context["cl"].result_list)

    assert rows("Ali@Example.test") == {mine}
    assert rows("li@example.test") == {mine, other}, "a part of an address still finds both"


def test_the_palette_opens_unmatched_money_by_its_name_and_by_a_bank_reference(client, operator):
    """The panel sends the operator to «پول‌های بلاتکلیف» by name, and a sender gives a reference."""
    from decimal import Decimal

    from django.utils import timezone

    from apps.payments.services import drop_unmatched_money, list_unmatched_money

    unmatched = reverse("admin:orders_order_unmatched")
    names = ("بلاتکلیف", "پول بلاتکلیف", "پول‌های بلاتکلیف", "تعیین تکلیف پول")
    for typed in names:
        assert unmatched in [item.link for item in _palette(client, typed)], typed

    def listed(reference, amount, note=""):
        return list_unmatched_money(
            actor=operator,
            amount=Decimal(amount),
            bank_ref=reference,
            arrived_on=timezone.localdate(),
            note=note,
        )

    row, wrong = listed("STRAY-77", 6_400_000, "کارت ۶۰۳۷، آقای رضایی"), listed("STRAY-77", 9)
    drop_unmatched_money(money_id=wrong.pk, actor=operator, reason="اشتباه")
    page = reverse("admin:orders_order_close_unmatched", args=[row.pk])
    for typed in ("STRAY-77", "STRAY-۷۷"):
        [found] = [item for item in _palette(client, typed) if item.link.startswith(unmatched)]
        assert found.link == page and found.title == "STRAY-77، ۶,۴۰۰,۰۰۰ تومان"
        assert found.is_private and found.icon and "رضایی" not in found.description

    # For whoever records payments, as the page itself.
    rights = ["view_order", "change_order", "change_orderitem"]
    helper = _staff_with(*rights)
    client.force_login(helper)
    assert not [item for item in _palette(client, "STRAY-77") if unmatched in item.link]
    helper.user_permissions.add(Permission.objects.get(codename="add_payment"))
    client.force_login(helper)
    assert [item.link for item in _palette(client, "STRAY-77")] == [page]
    assert client.get(page).status_code == 200
