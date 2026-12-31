"""What one plan promises otherwise than its product: on the page, in an order and in the panel."""

# ruff: noqa: F811

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.catalog import supplier_watch, transfer
from apps.catalog.models import Plan, Product
from apps.catalog.tests.test_admin import (  # noqa: F401
    catalogue,
    change_url,
    form_of,
    operator,
    plan_prefix,
)
from apps.catalog.tests.test_cards import offers  # noqa: F401
from apps.catalog.tests.test_catalog_lists import cell, words
from apps.catalog.tests.test_catalog_way_back import helper  # noqa: F401
from apps.catalog.tests.test_plan_follows_supplier import Suppliers, _link, suppliers  # noqa: F401
from apps.catalog.tests.test_supplier_watch import _make_plan
from apps.core.tests.test_panel_session import browser_cookies
from apps.orders import services
from apps.orders.services import OrderLine
from apps.orders.tests.conftest import buyer  # noqa: F401
from apps.orders.tests.test_delivery import deliver
from apps.orders.tests.test_paid_cancellation import paid_order

pytestmark = pytest.mark.django_db

OWN: dict[str, Any] = {
    "warranty": "days_7",
    "delivery_hours": 3,
    "refund_note": "فقط تعویض دارد.",
    "usage_notes": "- فقط روی یک دستگاه",
}


@pytest.fixture
def pair(offers: Product) -> tuple[Plan, Plan]:
    """A product of two plans that promise the same: 28 days of warranty, within a day."""
    Product.objects.filter(pk=offers.pk).update(
        warranty="days_28",
        delivery_hours=24,
        delivery_type="ready_account",
        renewable=True,
        refund_note="",
        usage_notes="- روی دو دستگاه",
    )
    first, second = Plan.objects.filter(product=offers).order_by("sort_order")
    return first, second


def give(plan: Plan, **terms: Any) -> Plan:
    Plan.objects.filter(pk=plan.pk).update(**terms)
    return Plan.objects.select_related("product").get(pk=plan.pk)


def page_of(client: Client, plan: Plan, chosen: Plan | None = None) -> str:
    query = {"plan": chosen.pk} if chosen else {}
    return client.get(reverse("product", args=[plan.product.slug]), query).content.decode()


def in_sight(body: str) -> str:
    """The page's words without the blocks of the plans that are not chosen."""
    hidden = r'<(\w+)[^>]*data-plan-terms="[^"]*" hidden[^>]*>.*?</\1>'
    return " ".join(re.sub(r"<[^>]+>", " ", re.sub(hidden, "", body, flags=re.S)).split())


# What a plan promises


def test_a_plan_without_terms_of_its_own_follows_its_product(pair: tuple[Plan, Plan]) -> None:
    plan = give(pair[0])
    assert plan.terms is plan.product
    Product.objects.filter(pk=plan.product_id).update(warranty="full_period")
    assert give(plan).terms.warranty == "full_period"


def test_only_what_a_plan_has_of_its_own_differs(pair: tuple[Plan, Plan]) -> None:
    plan = give(pair[1], warranty="none", renewable=False)
    assert (plan.terms.warranty, plan.terms.renewable, plan.is_renewable) == ("none", False, False)
    assert plan.terms.delivery_hours == 24 and plan.terms.usage_notes == "- روی دو دستگاه"
    # The product in hand is untouched.
    assert (plan.product.warranty, plan.product.renewable) == ("days_28", True)
    assert give(pair[0]).is_renewable


def test_the_products_sentence_about_time_does_not_hide_a_plans_own_hours(
    pair: tuple[Plan, Plan],
) -> None:
    Product.objects.filter(pk=pair[0].product_id).update(delivery_note="تحویل همان روز")
    assert give(pair[0]).terms.delivery_sentence == "تحویل همان روز"
    assert give(pair[1], delivery_hours=3).terms.delivery_sentence == "تحویل تا ۳ ساعت"
    own = give(pair[1], delivery_hours=3, delivery_note="تا آخر شب")
    assert own.terms.delivery_sentence == "تا آخر شب"


def test_a_plan_can_say_that_a_text_of_its_product_is_not_for_it(pair: tuple[Plan, Plan]) -> None:
    Product.objects.filter(pk=pair[0].product_id).update(refund_note="فقط تعویض", delivery_note="x")
    none = {name: "موضوعیت ندارد." for name in ("refund_note", "delivery_note", "usage_notes")}
    terms = give(pair[1], **none).terms
    assert (terms.refund_note, terms.delivery_note, terms.usage_notes_shown) == ("", "", "")


def test_a_plans_hours_stay_inside_the_shops_promise(pair: tuple[Plan, Plan]) -> None:
    plan = give(pair[0])
    plan.delivery_hours = 49
    with pytest.raises(ValidationError) as refused:
        plan.full_clean()
    assert "delivery_hours" in refused.value.message_dict
    with pytest.raises(IntegrityError), transaction.atomic():
        give(plan, delivery_hours=0)


# The product page


def test_plans_that_promise_the_same_leave_the_page_as_it_was(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    body = page_of(client, pair[0])
    assert "data-plan-terms" not in body
    give(pair[1], warranty="days_28", delivery_hours=24)
    assert "data-plan-terms" not in page_of(client, pair[0])


def test_the_page_says_the_terms_of_the_chosen_plan(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    first, second = pair
    give(second, **OWN)
    for chosen, warranty, hours, notes in (
        (first, "۲۸ روز", "۲۴", "روی دو دستگاه"),
        (second, "۷ روز", "۳", "فقط روی یک دستگاه"),
    ):
        text = in_sight(page_of(client, first, chosen))
        others = {"روی دو دستگاه", "فقط روی یک دستگاه"} - {notes}
        assert f"گارانتی تا {warranty} پس از تحویل" in text
        assert f"تا {hours} ساعت پس از تأیید پرداخت" in text
        assert notes in text and not any(other in text for other in others)
        assert ("فقط تعویض دارد." in text) == (chosen == second)
        # Beside the choice too, in sight of whoever is choosing.
        assert re.search(rf"انتخاب شما .*گارانتی {warranty}ه، تحویل تا {hours} ساعت", text)


def test_a_term_only_one_plan_has_is_kept_for_it(client: Client, pair: tuple[Plan, Plan]) -> None:
    first, second = pair
    give(second, delivery_type="on_customer_account", renewable=False)
    assert "برای فعال‌سازی باید رمز اکانتم رو بدم؟" not in in_sight(page_of(client, first))
    assert "روی همین اکانت، با قیمت روز" in in_sight(page_of(client, first))
    chosen = in_sight(page_of(client, first, second))
    assert "برای فعال‌سازی باید رمز اکانتم رو بدم؟" in chosen
    assert "روی همین اکانت، با قیمت روز" not in chosen


def test_a_card_says_the_delivery_of_the_plan_whose_price_it_shows(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    category = reverse("category", args=[pair[0].product.category.slug])
    card = r'pcard__terms">([^<]*)<'
    give(pair[1], delivery_hours=3)
    assert re.search(card, client.get(category).content.decode())[1] == "تحویل تا ۲۴ ساعت"
    give(pair[0], delivery_hours=6)
    assert re.search(card, client.get(category).content.decode())[1] == "تحویل تا ۶ ساعت"


def test_the_quick_choice_says_a_delivery_beside_each_plan_where_they_differ(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    def sheet() -> str:
        body = page_of(client, pair[0])
        return body[body.index('id="quick-plans"') :].split("</section>")[0]

    assert sheet().count("تحویل تا") == 1
    give(pair[1], delivery_hours=3)
    assert "تحویل تا ۲۴ ساعت" in sheet() and "تحویل تا ۳ ساعت" in sheet()
    assert sheet().count("تحویل تا") == 2


def test_a_price_that_moves_to_another_plan_takes_its_delivery_along(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    """A discount that ends on an open page: the next price is another plan's."""
    first, second = pair
    ends = timezone.now() + timedelta(hours=1)
    give(second, delivery_hours=3, promo_price=1_000_000, promo_ends_at=ends)
    home = client.get(reverse("home")).content.decode()
    slas = re.findall(r'po-core__sla">.*?<span>([^<]*)</span>', home, re.S)
    assert slas[0] == "تحویل تا ۳ ساعت" and slas[-1] == "تحویل تا ۲۴ ساعت"
    page = client.get(reverse("category", args=[first.product.category.slug])).content.decode()
    assert re.search(r'pcard__terms">([^<]*)<', page)[1] == "تحویل تا ۳ ساعت"
    assert re.search(r'data-card-price [^>]*data-terms="([^"]*)"', page)[1] == "تحویل تا ۲۴ ساعت"


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_an_open_card_changes_its_delivery_with_its_price(
    browser: Any, live_server: Any, pair: tuple[Plan, Plan]
) -> None:
    first, second = pair
    ends = timezone.now() + timedelta(seconds=6)
    give(second, delivery_hours=3, promo_price=1_000_000, promo_ends_at=ends)
    with browser.new_page(viewport={"width": 390, "height": 850}) as page:
        page.goto(live_server.url + reverse("category", args=[first.product.category.slug]))
        expect(page.locator(".pcard__terms")).to_have_text("تحویل تا ۳ ساعت")
        expect(page.locator(".pcard__terms")).to_have_text("تحویل تا ۲۴ ساعت", timeout=9000)
        expect(page.locator(".pcard__price-state")).to_contain_text("۱,۴۵۰,۰۰۰")


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [390, 1440])
def test_choosing_a_plan_changes_the_terms_at_once(
    browser: Any, live_server: Any, pair: tuple[Plan, Plan], width: int
) -> None:
    first, second = pair
    give(second, **OWN, renewable=False)
    with browser.new_page(viewport={"width": width, "height": 850}) as page:
        page.goto(live_server.url + first.product.get_absolute_url())
        badges, facts = page.locator(".pdp__meta"), page.locator(".pdp__facts")
        expect(badges).to_contain_text("گارانتی")
        assert "۲۸ روز" in badges.inner_text() and "۷ روز" not in badges.inner_text()
        for chosen, there, gone in ((second, "۷ روز", "۲۸ روز"), (first, "۲۸ روز", "۷ روز")):
            page.locator(f".plan:has(input[value='{chosen.pk}'])").click()
            for place in (badges, facts, page.locator(".buybox__selection")):
                assert there in place.inner_text() and gone not in place.inner_text()
            shown = page.locator("#before-buying").inner_text()
            assert ("فقط تعویض دارد." in shown) == (chosen == second)
            assert ("تمدید" in facts.inner_text()) == (chosen == first)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_coming_back_to_the_page_keeps_the_choice_and_its_terms_together(
    browser: Any, live_server: Any, pair: tuple[Plan, Plan]
) -> None:
    """The browser puts the choice back by itself, after the page's script has run."""
    first, second = pair
    give(second, **OWN)
    with browser.new_page(viewport={"width": 390, "height": 850}) as page:
        page.goto(live_server.url + first.product.get_absolute_url())
        page.locator(f".plan:has(input[value='{second.pk}'])").click()
        page.goto(live_server.url + reverse("home"))
        page.go_back()
        expect(page.locator(f"input[value='{second.pk}']")).to_be_checked()
        for place in (".pdp__meta", ".pdp__facts", ".buybox__selection"):
            expect(page.locator(place)).to_contain_text("۷ روز", use_inner_text=True)
        expect(page.locator("[data-selected-title]")).to_have_text(second.title)


# Orders, the cart and suppliers


def test_an_order_keeps_the_terms_of_the_plan_that_was_bought(
    buyer: User, operator: User, pair: tuple[Plan, Plan]
) -> None:
    first, second = pair
    mine = give(second, **OWN, renewable=False)
    _order, items = paid_order(buyer, operator, [OrderLine(give(first), 1), OrderLine(mine, 1)])
    kept = {item.plan_id: item for item in items}
    facts = kept[second.pk].product_snapshot
    assert {name: facts[name] for name in OWN} == OWN
    assert kept[first.pk].product_snapshot["warranty"] == "days_28"
    # Its own deadline, and its own answer on renewing.
    hours = {pk: (item.due_at - item.paid_at).total_seconds() / 3600 for pk, item in kept.items()}
    assert hours[second.pk] < hours[first.pk]
    for pk, item in kept.items():
        deliver(item, operator, expires_at=timezone.localdate() + timedelta(days=10))
        item.refresh_from_db()
        refused = services.renewal_refusal(item) == services.RENEWAL_CLOSED
        assert refused == (pk == second.pk)


def test_the_cart_promises_the_longest_time_among_its_plans(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    give(pair[0], delivery_hours=5)
    give(pair[1], delivery_hours=3)
    for plan in pair:
        client.post(reverse("cart-add"), {"plan": plan.pk, "quantity": 1})
    body = client.get(reverse("cart")).content.decode()
    assert "تحویل تا ۵ ساعت پس از تأیید پرداخت" in body
    assert "تحویل تا ۳ ساعت" in body and "۲۴ ساعت" not in body


def test_an_offer_is_compared_with_what_the_plan_itself_promises(suppliers: Suppliers) -> None:
    plan = _make_plan()
    [link] = _link(plan, suppliers.says("first", 10, 5))
    item = link.supplier_item
    item.warranty_bucket, item.warranty_min_days = "short", 7
    before = supplier_watch.compute_promise_fingerprint(link, give(plan, warranty="none"))
    assert not supplier_watch.compare_plan_and_offer(link, give(plan)).warnings
    own = give(plan, warranty="days_28")
    assert supplier_watch.compare_plan_and_offer(link, own).warnings
    assert supplier_watch.compute_promise_fingerprint(link, own) != before


# The panel


def test_the_form_takes_a_plans_own_terms_and_an_empty_one_stays_the_products(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    plan = catalogue["live"].plans.get()
    url = change_url(catalogue["live"])
    data = form_of(client, url)
    prefix = plan_prefix(data, plan)
    data |= {f"{prefix}-warranty": ["days_7"], f"{prefix}-renewable": ["false"], "_save": ["1"]}
    assert client.post(url, data).status_code == 302
    plan.refresh_from_db()
    assert plan.own_terms == {"warranty": "days_7", "renewable": False}
    # Opened again, the closed line says what is its own.
    page = " ".join(client.get(url).content.decode().split())
    assert re.search(r"<h4>شرایط این پلن</h4><span[^>]*>گارانتی: تا ۷ روز[^<]*، بدون تمدید<", page)
    # Back to the product's.
    data = form_of(client, url)
    data |= {f"{prefix}-warranty": [""], f"{prefix}-renewable": ["unknown"], "_save": ["1"]}
    assert client.post(url, data).status_code == 302
    plan.refresh_from_db()
    assert plan.own_terms == {}


def test_the_plans_own_page_says_what_an_empty_term_stands_for(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    product = catalogue["live"]
    Product.objects.filter(pk=product.pk).update(warranty="days_28", delivery_hours=12)
    plan = product.plans.get()
    body = client.get(reverse("admin:catalog_plan_change", args=[plan.pk])).content.decode()
    warranty = re.search(r'<select name="warranty".*?</select>', body, re.S)[0]
    assert re.search(
        r'<option value="" selected[^>]*>\s*مثل محصول \(تا ۲۸ روز پس از تحویل\)', warranty
    )
    assert 'placeholder="مثل محصول (۱۲)"' in body


def test_a_placeholder_in_a_plans_own_text_never_reaches_a_live_page(
    catalogue: dict[str, Product],
) -> None:
    plan = catalogue["live"].plans.get()
    plan.usage_notes = "- [تصمیم مالک]"
    with pytest.raises(ValidationError) as refused:
        plan.full_clean()
    assert "usage_notes" in refused.value.message_dict


def test_a_plans_own_terms_go_out_and_come_back(pair: tuple[Plan, Plan]) -> None:
    def told() -> dict[str, Any]:
        return transfer.product_content(Product.objects.get(pk=pair[0].product_id))

    before = told()
    empty = {"warranty": "", "delivery_hours": None, "renewable": None}
    assert empty.items() <= before["plans"][1].items()
    # The mark is that of a file made before plans had terms.
    old = [{n: v for n, v in plan.items() if n not in Plan.TERMS} for plan in before["plans"]]
    assert transfer._mark(before | {"plans": old}) == before["base"]
    give(pair[1], warranty="days_7")
    after = told()
    assert after["plans"][1]["warranty"] == "days_7" and after["plans"][0]["warranty"] == ""
    assert after["base"] != before["base"]
    # It comes back in, and an empty one is the product's again.
    Product.objects.filter(pk=pair[0].product_id).update(status="draft")
    sent = json.loads(json.dumps(told()))
    sent["plans"][1] |= {"warranty": "", "delivery_hours": 4}
    transfer.save_product(sent)
    assert give(pair[1]).own_terms == {"delivery_hours": 4}
    # Sent again, as when the answer was lost.
    transfer.save_product(sent)


def test_whoever_may_only_look_reads_that_an_empty_term_is_the_products(
    client: Client, catalogue: dict[str, Product]
) -> None:
    plan = catalogue["live"].plans.get()
    Plan.objects.filter(pk=plan.pk).update(warranty="days_7")
    viewer = User.objects.create_user("viewer@example.test", "x", is_staff=True)
    viewer.user_permissions.set(
        Permission.objects.filter(codename__in=["view_product", "view_plan"])
    )
    client.force_login(viewer)
    for url in (
        change_url(catalogue["live"]),
        reverse("admin:catalog_plan_change", args=[plan.pk]),
    ):
        text = words(client.get(url).content.decode())
        part = text[text.index("شرایط این پلن") :]
        assert "نوع تحویل مثل محصول مهلت تحویل (ساعت) مثل محصول" in part
        assert "گارانتی تا ۷ روز پس از تحویل قابل تمدید مثل محصول" in part and "نامشخص" not in part


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_every_plan_on_the_form_says_how_to_leave_a_text_out(
    client: Client, operator: User, browser: Any, live_server: Any, pair: tuple[Plan, Plan]
) -> None:
    with browser.new_context(viewport={"width": 1440, "height": 900}) as context:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.goto(live_server.url + change_url(pair[0].product))
        page.evaluate("document.querySelectorAll('details').forEach(e => e.open = true)")
        for box in ("refund_note", "usage_notes", "delivery_note"):
            for row in (0, 1):
                help_text = page.locator(f"#id_plans-{row}-{box}_helptext")
                assert help_text.bounding_box()["height"] > 10, (box, row)
        # The other boxes of a second plan stay quiet.
        assert page.locator("#id_plans-1-cost_price_helptext").bounding_box()["height"] < 2


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("off_sale", [{"stock_quantity": 0}, {"is_available": False}])
def test_the_preview_shows_the_terms_of_the_plan_being_edited(
    client: Client,
    operator: User,
    browser: Any,
    live_server: Any,
    pair: tuple[Plan, Plan],
    off_sale: dict[str, Any],
) -> None:
    """On sale or not: a plan is often prepared while it is switched off."""
    plan = give(pair[1], **OWN, **off_sale)
    with browser.new_context(viewport={"width": 1440, "height": 900}) as context:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        for url, prefix in (
            (change_url(plan.product), "plans-1-"),
            (reverse("admin:catalog_plan_change", args=[plan.pk]), ""),
        ):
            page.goto(live_server.url + url)
            page.evaluate("document.querySelectorAll('details').forEach(e => e.open = true)")
            frame = page.frame_locator(".snapshot-panel iframe")
            for field, said in (
                ("warranty", "۷ روز"),
                ("delivery_hours", "۳ ساعت"),
                ("refund_note", "فقط تعویض دارد."),
                ("usage_notes", "فقط روی یک دستگاه"),
            ):
                page.locator(f"[data-snapshot-field={prefix}{field}]").click()
                expect(frame.locator(".snapshot-highlight")).to_contain_text(
                    said, use_inner_text=True
                )


# The page the owner buys from


def test_the_page_a_plan_is_bought_from_opens_from_the_lists_and_the_forms(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    plan = catalogue["live"].plans.get()
    Plan.objects.filter(pk=plan.pk).update(supplier_url="https://shop.example/grok")
    link = r'<a[^>]*href="https://shop\.example/grok"[^>]*target="_blank"[^>]*>'
    for url in (
        change_url(catalogue["live"]),
        reverse("admin:catalog_plan_change", args=[plan.pk]),
        reverse("admin:catalog_plan_changelist"),
        reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk]),
        reverse("admin:catalog_product_supplier_watch") + "?filter=missing",
    ):
        body = client.get(url).content.decode()
        assert len(re.findall(link, body)) == 1, url
        # The one way there keeps the form that is open.
        assert body.count('href="https://shop.example/grok"') == 1, url
    body = client.get(reverse("admin:catalog_plan_changelist")).content.decode()
    # A plan supplied by hand is not waiting for a supplier.
    assert words(cell(body, "supply_source", plan.product.slug)).startswith("باز کردن صفحه‌ی خرید")


def test_staff_never_see_where_a_plan_is_bought(
    client: Client, helper: User, catalogue: dict[str, Product]
) -> None:
    plan = catalogue["live"].plans.get()
    Plan.objects.filter(pk=plan.pk).update(supplier_url="https://shop.example/grok")
    for url in (
        change_url(catalogue["live"]),
        reverse("admin:catalog_plan_change", args=[plan.pk]),
        reverse("admin:catalog_plan_changelist"),
    ):
        response = client.get(url)
        assert response.status_code == 200 and "shop.example" not in response.content.decode()
