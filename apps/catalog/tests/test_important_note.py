"""The note a buyer has to read first: on the page, in the cart, with the order and in the panel."""

# ruff: noqa: F811

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.catalog import transfer
from apps.catalog.models import Plan, Product
from apps.catalog.tests.test_admin import (  # noqa: F401
    catalogue,
    change_url,
    form_of,
    operator,
    plan_prefix,
)
from apps.catalog.tests.test_cards import offers  # noqa: F401
from apps.catalog.tests.test_plan_terms import give, in_sight, page_of, pair  # noqa: F401
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.conftest import buyer  # noqa: F401
from apps.payments.services import quote_checkout

pytestmark = pytest.mark.django_db

NOTE = "توجه: این اشتراک فقط شامل Grok AI می‌شود و ورود به Cursor شامل گارانتی نیست."
OWN = "این پلن روی اکانت سازمانی فعال نمی‌شود."


def note_of(product: Product, text: str = NOTE) -> None:
    Product.objects.filter(pk=product.pk).update(important_note=text)


def said(body: str) -> str:
    return re.sub(r"[\u2066-\u2069]", "", in_sight(body))


def test_the_release_before_this_one_can_still_add_a_product_and_a_plan() -> None:
    """A rollback runs it on this schema, and its inserts name no note (docs/runbooks/deploy.md)."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_name FROM information_schema.columns "
            "WHERE column_name = 'important_note' AND column_default IS NOT NULL"
        )
        assert {row[0] for row in cursor} == {"catalog_product", "catalog_plan"}


# The product page


def test_a_page_without_a_note_draws_nothing(client: Client, pair: tuple[Plan, Plan]) -> None:
    assert "buybox__important" not in page_of(client, pair[0])


def test_the_note_stands_between_the_price_and_the_button(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    note_of(pair[0].product)
    body = page_of(client, pair[0])
    assert body.count("buybox__important") == 1 and NOTE in said(body)
    places = [
        body.index(mark) for mark in ("buybox__selection", "buybox__important", "buybox__cta")
    ]
    assert places == sorted(places)
    # It is told from the everyday notices beside it, by eye and by ear.
    assert "نکته‌ی مهم: " + NOTE in said(body)
    button = re.search(r"<button[^>]*buybox__cta[^>]*>", body)[0]
    assert 'aria-describedby="important-note"' in button and 'id="important-note"' in body


def test_a_plans_own_note_takes_the_place_of_its_products(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    first, second = pair
    note_of(first.product)
    give(second, important_note=OWN)
    for chosen, there, gone in ((first, NOTE, OWN), (second, OWN, NOTE)):
        text = said(page_of(client, first, chosen))
        assert there in text and gone not in text
    # One of them can also have none.
    give(second, important_note="موضوعیت ندارد")
    text = said(page_of(client, first, second))
    assert NOTE not in text and "موضوعیت" not in text


def test_the_note_is_plain_text(client: Client, buyer: User, pair: tuple[Plan, Plan]) -> None:
    unsafe = '<script>alert("1")</script> **مهم**'
    note_of(pair[0].product, unsafe)
    order = place_order(user=buyer, lines=[OrderLine(give(pair[0]), 1)])
    client.force_login(buyer)
    client.post(reverse("cart-add"), {"plan": pair[0].pk, "quantity": 1})
    for body in (
        page_of(client, pair[0]),
        client.get(reverse("cart")).content.decode(),
        client.get(reverse("order-detail", args=[order.order_number])).content.decode(),
    ):
        assert "<script>alert" not in body and "&lt;<bdi>script</bdi>" in body
        assert "**مهم**" in body


# The cart, checkout and the order


def test_the_cart_and_checkout_say_it_beside_the_item(
    client: Client, buyer: User, pair: tuple[Plan, Plan]
) -> None:
    give(pair[1], important_note=OWN)
    client.force_login(buyer)
    for plan in pair:
        client.post(reverse("cart-add"), {"plan": plan.pk, "quantity": 1})
    cart = client.get(reverse("cart")).content.decode()
    lines = re.findall(r'<article class="cart-line".*?</article>', cart, re.S)
    assert [OWN in line for line in lines] == [False, True]
    checkout = client.get(reverse("checkout")).content.decode()
    items = re.findall(r'<article class="checkout-item".*?</article>', checkout, re.S)
    assert [OWN in item for item in items] == [False, True]


def test_a_note_that_changed_before_the_order_is_shown_again(
    client: Client, buyer: User, pair: tuple[Plan, Plan]
) -> None:
    client.force_login(buyer)
    client.post(reverse("cart-add"), {"plan": pair[0].pk, "quantity": 1})
    before = quote_checkout(user=buyer).purchase.terms_digest()
    note_of(pair[0].product)
    assert quote_checkout(user=buyer).purchase.terms_digest() != before


def test_an_order_keeps_the_note_of_the_day_it_was_placed(
    client: Client, buyer: User, pair: tuple[Plan, Plan]
) -> None:
    product = pair[0].product
    note_of(product)
    order = place_order(user=buyer, lines=[OrderLine(give(pair[0]), 1)])
    note_of(product, "متن بعدی")
    owner = User.objects.create_superuser("owner@example.test")
    for account, url in (
        (buyer, reverse("order-detail", args=[order.order_number])),
        (owner, reverse("admin:orders_order_change", args=[order.pk])),
    ):
        client.force_login(account)
        text = said(client.get(url).content.decode())
        assert NOTE in text and "متن بعدی" not in text


def test_an_order_without_a_note_shows_none(
    client: Client, buyer: User, pair: tuple[Plan, Plan]
) -> None:
    order = place_order(user=buyer, lines=[OrderLine(give(pair[0]), 1)])
    # One from before there were notes has no word of them.
    item = order.items.get()
    del item.product_snapshot["important_note"]
    item.save(update_fields=["product_snapshot"])
    note_of(pair[0].product)
    owner = User.objects.create_superuser("owner@example.test")
    for account, url in (
        (buyer, reverse("order-detail", args=[order.order_number])),
        (owner, reverse("admin:orders_order_change", args=[order.pk])),
    ):
        client.force_login(account)
        text = said(client.get(url).content.decode())
        assert NOTE not in text and "نکته‌ی مهم" not in text


# The panel, and a save from outside


def test_the_forms_take_the_note_of_the_product_and_of_a_plan(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    live = catalogue["live"]
    plan = live.plans.get()
    data = form_of(client, change_url(live))
    data |= {"important_note": [NOTE], f"{plan_prefix(data, plan)}-important_note": [OWN]}
    assert client.post(change_url(live), data | {"_save": ["1"]}).status_code == 302
    live.refresh_from_db()
    plan.refresh_from_db()
    assert (live.important_note, plan.own_terms) == (NOTE, {"important_note": OWN})
    url = reverse("admin:catalog_plan_change", args=[plan.pk])
    data = form_of(client, url, "plan_form") | {"important_note": [""], "_save": ["1"]}
    assert client.post(url, data).status_code == 302
    plan.refresh_from_db()
    assert plan.own_terms == {} and plan.terms.important_note == NOTE


def test_a_note_of_several_lines_is_one_paragraph_and_nothing_to_say_is_nothing(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    live = catalogue["live"]
    data = form_of(client, change_url(live)) | {"_save": ["1"]}
    lines = ["ن" * 99, "ن" * 99, "ن" * 100]
    sent = data | {"important_note": ["\r\n".join(lines)]}
    assert client.post(change_url(live), sent).status_code == 302
    live.refresh_from_db()
    assert live.important_note == " ".join(lines)
    # What the panel teaches for the notes on use, written here, is shown to no customer.
    nothing = dict.fromkeys(("important_note", "refund_note"), ["موضوعیت ندارد"])
    data = form_of(client, change_url(live)) | {"_save": ["1"]} | nothing
    assert client.post(change_url(live), data).status_code == 302
    live.refresh_from_db()
    assert (live.important_note, live.refund_note) == ("", "")


def test_a_note_is_300_characters_at_most_and_holds_no_placeholder(
    catalogue: dict[str, Product],
) -> None:
    for text in ("ن" * 301, "فقط برای [تصمیم مالک]"):
        for row in (catalogue["live"], catalogue["live"].plans.get()):
            row.important_note = text
            with pytest.raises(ValidationError) as refused:
                row.full_clean()
            assert "important_note" in refused.value.message_dict


def test_a_save_from_outside_carries_the_note_and_wipes_no_other(pair: tuple[Plan, Plan]) -> None:
    first, second = pair
    Product.objects.filter(pk=first.product_id).update(status="draft")

    def told() -> dict[str, Any]:
        found = transfer.product_content(Product.objects.get(pk=first.product_id))
        return dict(json.loads(json.dumps(found)))

    before = told()
    # A page read before there were notes is still the same page.
    old = {name: value for name, value in before.items() if name != "important_note"}
    old["plans"] = [
        {name: value for name, value in plan.items() if name != "important_note"}
        for plan in old["plans"]
    ]
    assert transfer._mark(old) == before["base"]
    before["plans"][1] |= {"important_note": OWN}
    saved = transfer.save_product(before | {"important_note": NOTE})
    assert saved.important_note == NOTE
    assert [plan.important_note for plan in saved.plans.all()] == ["", OWN]
    # Named by nobody, both stay.
    after = told()
    del after["important_note"], after["plans"][1]["important_note"]
    saved = transfer.save_product(after | {"name": "Claude Pro Max"})
    assert (saved.name, saved.important_note) == ("Claude Pro Max", NOTE)
    assert [plan.important_note for plan in saved.plans.all()] == ["", OWN]
    # One written in the panel while the page was being made elsewhere is not written over.
    made = told()
    note_of(first.product, f"{NOTE} تازه")
    with pytest.raises(transfer.Refused, match="read it again"):
        transfer.save_product(made | {"important_note": NOTE})
    assert Product.objects.get(pk=first.product_id).important_note == f"{NOTE} تازه"


# In the browser


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_choosing_a_plan_on_a_phone_changes_its_note_and_its_official_price(
    browser: Any, live_server: Any, pair: tuple[Plan, Plan], settings: Any
) -> None:
    from apps.catalog.models import SupplierSettings

    first, second = pair
    SupplierSettings.objects.update_or_create(pk=1, defaults={"usdt_rate_toman": 291_000})
    note_of(first.product)
    give(first, official_price_usd=20)
    give(second, important_note=OWN, official_price_usd="54.50")
    with browser.new_page(viewport={"width": 390, "height": 844}) as page:
        page.goto(live_server.url + first.product.get_absolute_url())
        box = page.locator(".buybox")
        for chosen, there, gone in (
            (first, (NOTE, "۲۰ دلار", "۵,۸۲۰,۰۰۰"), (OWN, "۵۴٫۵ دلار")),
            (second, (OWN, "۵۴٫۵ دلار", "۱۵,۸۶۰,۰۰۰"), (NOTE, "۲۰ دلار")),
            (first, (NOTE, "۲۰ دلار", "۵,۸۲۰,۰۰۰"), (OWN, "۵۴٫۵ دلار")),
        ):
            page.locator(f".plan:has(input[value='{chosen.pk}'])").click()
            text = re.sub(r"[\u2066-\u2069]", "", box.inner_text())
            assert all(words in text for words in there)
            assert not any(words in text for words in gone)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        # The bar that adds to the cart without the box: the cart says it then.
        page.evaluate("scrollTo({top: document.body.scrollHeight / 2, behavior: 'instant'})")
        page.locator(".buy-bar .btn").click()
        page.locator(".cart-toast a").click()
        expect(page.locator(".cart-line [data-notice=info]").first).to_contain_text("Grok AI")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_without_a_script_no_plan_wears_another_plans_note_or_price(
    browser: Any, live_server: Any, pair: tuple[Plan, Plan]
) -> None:
    from apps.catalog.models import SupplierSettings

    first, second = pair
    SupplierSettings.objects.update_or_create(pk=1, defaults={"usdt_rate_toman": 291_000})
    give(first, official_price_usd=20, important_note=OWN)
    with browser.new_context(java_script_enabled=False) as context:
        page = context.new_page()
        page.goto(live_server.url + first.product.get_absolute_url())
        told = page.locator(".buybox__important, .official")
        expect(told).to_have_count(2)
        for chosen, shown in ((first, 2), (second, 0), (first, 2)):
            page.locator(f".plan:has(input[value='{chosen.pk}'])").click()
            expect(told.locator("visible=true")).to_have_count(shown)


@pytest.mark.django_db
def test_a_save_from_outside_keeps_the_texts_as_the_panel_would(pair: tuple[Plan, Plan]) -> None:
    """Lines are joined and "not applicable" is empty, so the same file fits a second time."""
    product = pair[0].product
    Product.objects.filter(pk=product.pk).update(status="draft")
    sent = transfer.product_content(Product.objects.get(pk=product.pk))
    sent |= {"important_note": "خط یک\r\nخط  دو", "refund_note": "موضوعیت ندارد."}
    sent["plans"][0]["important_note"] = "پلن\nیک"
    saved = transfer.save_product(sent)
    assert (saved.important_note, saved.refund_note) == ("خط یک خط دو", "")
    assert saved.plans.get(title=sent["plans"][0]["title"]).important_note == "پلن یک"
    transfer.save_product(sent)
