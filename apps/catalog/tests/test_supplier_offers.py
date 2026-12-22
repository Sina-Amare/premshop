"""The offers list and one offer's panel: filters in the address, linking an offer to a plan
and acting on the link, always as an ordinary page and as the part a script asks for."""

from __future__ import annotations

import datetime
import re
from collections.abc import Iterator
from decimal import Decimal
from html import unescape
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.conf import settings
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog import supplier_feed, supplier_offers_admin, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    Product,
    SupplierItem,
    SupplierSnapshot,
)
from apps.catalog.tests.test_supplier_watch import _make_plan, _make_supplier_and_item

pytestmark = pytest.mark.django_db

FRAGMENT = {"X-Panel-Fragment": "1"}
OTHER_HOSTS = (
    "https://evil.example/admin/catalog/product/suppliers/offers/",
    "//evil.example/admin/catalog/product/suppliers/offers/",
    "/\\evil.example",
    "javascript:alert(1)",
    "/admin/../accounts/logout/",
    "/checkout/",
)


@pytest.fixture
def owner(client: Client) -> User:
    user = User.objects.create_superuser("owner-offers@example.test")
    client.force_login(user)
    return user


@pytest.fixture
def plan() -> Plan:
    return _make_plan()


@pytest.fixture
def offer() -> SupplierItem:
    return _offer()


def _offer(product_id: str = "offer-1", **kwargs: Any) -> SupplierItem:
    key = kwargs.pop("key", "sup_a")
    extra = {
        field: kwargs.pop(field) for field in ("section_key", "sold", "currency") if field in kwargs
    }
    if "currency" in extra:
        kwargs["currency"] = extra.pop("currency")
    _snapshot, item = _make_supplier_and_item(key=key, product_id=product_id, **kwargs)
    for field, value in extra.items():
        setattr(item, field, value)
    item.search_text = f"{item.name.lower()} {item.description.lower()} {product_id}"
    item.save()
    return item


def offers_url(**query: Any) -> str:
    base = reverse("admin:catalog_product_supplier_offers")
    return f"{base}?{urlencode(query, doseq=True)}" if query else base


def offer_url(item: SupplierItem, **query: Any) -> str:
    base = reverse("admin:catalog_product_supplier_offer", kwargs={"item_id": item.pk})
    return f"{base}?{urlencode(query)}" if query else base


def supplier_url(key: str = "sup_a", **query: Any) -> str:
    base = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": key})
    return f"{base}?{urlencode(query)}" if query else base


CREATE = "admin:catalog_product_supplier_watch_link_create"


def link_url(action: str, link: PlanSupplierLink | int) -> str:
    pk = link if isinstance(link, int) else link.pk
    return reverse(f"admin:catalog_product_supplier_watch_link_{action}", kwargs={"link_id": pk})


def body(response: Any) -> str:
    return response.content.decode()


def hrefs(html: str) -> list[str]:
    return [unescape(href) for href in re.findall(r'href="([^"]*)"', html)]


def names(response: Any) -> list[str]:
    return [offer["name"] for offer in response.context["offers"]]


def field(html: str, name: str, *, within: str) -> str:
    """The value of a hidden field in the form that posts to one address."""
    form = html[html.index(f'action="{within}"') :]
    match = re.search(rf'name="{name}" value="([^"]*)"', form[: form.index("</form>")])
    assert match is not None, f"{name} is not in the form for {within}"
    return unescape(match[1])


# ------------------------------------------------------------------- the filtered list


@pytest.fixture
def three_offers() -> dict[str, SupplierItem]:
    return {
        "chat": _offer("chat", name="ChatGPT Plus 1M", section_key="chatgpt", sold=5),
        "claude": _offer(
            "claude",
            name="Claude Pro 1M",
            section_key="claude",
            price="20.0000",
            usd_price="20.0000",
            sold=90,
            key="sup_b",
        ),
        "gift": _offer(
            "gift",
            name="Telegram gift",
            section_key="other",
            price="1.0000",
            usd_price="1.0000",
            stock_status="out_of_stock",
            available=0,
            sold=900,
        ),
    }


def test_every_filter_is_part_of_the_address_and_each_can_be_taken_off(
    client: Client, owner: User, three_offers: dict[str, SupplierItem]
) -> None:
    asked = {
        "supplier": ["sup_a", "sup_b"],
        "q": "1M",
        "stock": "in_stock",
        "max_usd": "10",
        "sort": "price_asc",
    }
    response = client.get(offers_url(**asked))
    assert names(response) == ["ChatGPT Plus 1M"]
    listing = parse_qs(urlsplit(response.context["list_url"]).query)
    assert listing == {
        "supplier": ["sup_a", "sup_b"],
        "q": ["1M"],
        "stock": ["in_stock"],
        "max_usd": ["10"],
        "sort": ["price_asc"],
    }
    # Taking one filter off leaves the others and the order as they were.
    chips = {chip["label"]: chip["href"] for chip in response.context["chips"]}
    without_price = parse_qs(urlsplit(chips["تا 10 دلار"]).query)
    assert without_price == {k: v for k, v in listing.items() if k != "max_usd"}
    without_supplier = parse_qs(urlsplit(chips["Supplier sup_b"]).query)
    assert without_supplier["supplier"] == ["sup_a"]
    assert names(client.get(chips["تا 10 دلار"])) == ["ChatGPT Plus 1M", "Claude Pro 1M"]


def test_a_filter_the_list_does_not_know_changes_nothing(
    client: Client, owner: User, three_offers: dict[str, SupplierItem]
) -> None:
    response = client.get(
        offers_url(
            section="nope",
            stock="x",
            warranty="x",
            linked="x",
            currency="zzz",
            supplier="nobody",
            plan="999999",
            page="77",
            sort="'; drop",
        )
    )
    assert response.status_code == 200
    assert response.context["matched_count"] == 3
    assert response.context["chips"] == []
    assert response.context["plan"] is None


def test_an_unsearched_list_starts_with_what_sells_and_a_search_with_the_cheapest(
    client: Client, owner: User, three_offers: dict[str, SupplierItem]
) -> None:
    # The gift sells most but cannot be bought now, so it stands after what can.
    assert names(client.get(offers_url())) == ["Claude Pro 1M", "ChatGPT Plus 1M", "Telegram gift"]
    searched = client.get(offers_url(q="1M"))
    assert names(searched) == ["ChatGPT Plus 1M", "Claude Pro 1M"]
    assert searched.context["filters"]["sort"] == "cheapest_available"
    # An order the operator picked stays, search or not.
    assert names(client.get(offers_url(sort="price_desc")))[0] == "Claude Pro 1M"


def test_offers_are_filtered_by_whether_a_plan_uses_them(
    client: Client, owner: User, plan: Plan, three_offers: dict[str, SupplierItem]
) -> None:
    supplier_watch.add_plan_link(plan.pk, three_offers["chat"].pk)
    linked = client.get(offers_url(linked="linked"))
    assert names(linked) == ["ChatGPT Plus 1M"]
    assert "ChatGPT Plus" in body(linked) and "در انتظار تأیید" in body(linked)
    unlinked = names(client.get(offers_url(linked="unlinked")))
    assert sorted(unlinked) == ["Claude Pro 1M", "Telegram gift"]
    assert names(client.get(supplier_url(linked="linked"))) == ["ChatGPT Plus 1M"]


def test_a_script_gets_only_the_parts_that_changed(
    client: Client, owner: User, plan: Plan, three_offers: dict[str, SupplierItem]
) -> None:
    for url in (offers_url(q="claude"), supplier_url("sup_b", q="claude")):
        page = client.get(url)
        part = client.get(url, headers=FRAGMENT)
        assert "X-Panel-Fragment" not in page.headers
        assert part.headers["X-Panel-Fragment"] == "1"
        assert "<html" not in body(part)
        assert names(part) == names(page) == ["Claude Pro 1M"]
        # The section list counts the same offers the results do.
        assert 'data-swap="supplier-section"' in body(part)
        options = body(part)[body(part).index('data-swap="supplier-section"') :]
        assert re.search(r'<option value="claude"[^>]*>[^<]*\(۱\)', options)
        for answer in (page, part):
            assert "no-store" in answer.headers["Cache-Control"]
            assert "private" in answer.headers["Cache-Control"]
    with_plan = client.get(offers_url(plan=plan.pk), headers=FRAGMENT)
    assert 'data-swap="supply-plan-bar"' in body(with_plan)


def test_a_supplier_pages_actions_lead_back_to_the_list_as_it_was(
    client: Client, owner: User, three_offers: dict[str, SupplierItem]
) -> None:
    url = supplier_url("sup_a", q="chat", linked="unlinked", sort="price_asc", page="1")
    saved = client.post(url, {"action": "save_rate", "usdt_rate": "290000"})
    assert saved.status_code == 302
    assert parse_qs(urlsplit(saved["Location"]).query) == {
        "q": ["chat"],
        "linked": ["unlinked"],
        "sort": ["price_asc"],
        "page": ["1"],
    }
    # The shared list's own rate form carries the address in a field instead.
    listed = client.get(offers_url(q="chat", stock="in_stock"))
    wanted = listed.context["list_url"]
    rate_url = reverse("admin:catalog_product_supplier_rate")
    assert field(body(listed), "next", within=rate_url) == wanted
    answer = client.post(rate_url, {"usdt_rate": "300000", "next": wanted})
    assert answer["Location"] == wanted


# --------------------------------------------------------------- one offer and its plans


def test_an_offer_suggests_the_plans_of_its_own_name_and_finds_the_rest(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    other = Product.objects.create(
        category=plan.product.category,
        name="Spotify Premium",
        slug="spotify-premium",
        warranty=Product.Warranty.DAYS_28,
        status=Product.Status.DRAFT,
    )
    draft_plan = Plan.objects.create(
        product=other,
        title="۳ ماهه",
        duration_days=90,
        cost_price=Decimal(1),
        sale_price=Decimal(900_000),
        input_type=Plan.InputType.NONE,
        telegram_required=False,
    )
    page = body(client.get(offer_url(offer)))
    assert f'name="plan_id" value="{plan.pk}"' in page
    assert "هم‌مدت با پیشنهاد" in page
    assert f'name="plan_id" value="{draft_plan.pk}"' not in page

    # A search finds a product of another name, a draft too, and says that it is one.
    found = body(client.get(offer_url(offer, plan_q="spotify"), headers=FRAGMENT))
    assert f'name="plan_id" value="{draft_plan.pk}"' in found
    assert other.get_status_display() in found
    missing = client.get(offer_url(offer, plan_q="چیزی که نیست"))
    assert "محصولی با این نام در فروشگاه پیدا نکردیم" in body(missing)
    # The way out of an empty search adds the product and comes back to this offer.
    add = next(h for h in hrefs(body(missing)) if reverse("admin:catalog_product_add") in h)
    assert parse_qs(urlsplit(add).query)["return_to"][0].startswith(offer_url(offer))


def test_two_products_of_one_name_are_told_apart_by_how_they_are_delivered(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    twin = _make_plan(
        slug="chatgpt-own-account", delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT
    )
    for query in ({}, {"plan_q": "chatgpt"}):
        html = body(client.get(offer_url(offer, **query), headers=FRAGMENT))
        for product in (plan.product, twin.product):
            assert f">{product.get_delivery_type_display()}</span>" in html, query


def test_linking_as_a_page_leads_to_the_product_and_back_to_the_same_row(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    list_url = client.get(offers_url(q="chatgpt", stock="in_stock")).context["list_url"]
    # Without a script every step is a link or a form of the page before it.
    row = body(client.get(list_url))
    opened = next(h for h in hrefs(row) if h.startswith(offer_url(offer)))
    page = body(client.get(opened))
    assert field(page, "next", within=reverse(CREATE)) == list_url

    posted = client.post(
        reverse(CREATE),
        {
            "supplier_item_id": offer.pk,
            "plan_id": plan.pk,
            "offer_page": "1",
            "next": list_url,
        },
    )
    assert posted.status_code == 302
    link = PlanSupplierLink.objects.get(plan=plan, supplier_item=offer)
    landed = urlsplit(posted["Location"])
    assert landed.path == offer_url(offer)
    assert parse_qs(landed.query) == {"next": [list_url], "linked": [str(link.pk)]}

    after = client.get(posted["Location"], follow=True)
    html = body(after)
    assert "تأمین‌کننده‌ی اصلی" in html and list_url in hrefs(html)
    product_url = reverse("admin:catalog_product_change", args=[plan.product_id])
    details = next(h for h in hrefs(html) if h.startswith(product_url))
    back = parse_qs(urlsplit(details).query)["return_to"][0]
    assert back == f"{list_url}#offer-{offer.pk}"
    # The address the product page gets is one it accepts and shows.
    assert f'href="{list_url.replace("&", "&amp;")}#offer-{offer.pk}"' in body(client.get(details))


def test_linking_in_place_answers_with_the_panel_and_the_rows_new_button(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    list_url = offers_url(q="chatgpt")
    answer = client.post(
        reverse(CREATE),
        {
            "supplier_item_id": offer.pk,
            "plan_id": plan.pk,
            "offer_page": "1",
            "next": list_url,
        },
        headers=FRAGMENT,
    )
    html = body(answer)
    assert answer.status_code == 200
    assert answer.headers["X-Panel-Fragment"] == "1"
    assert "no-store" in answer.headers["Cache-Control"]
    assert 'role="status"' in html and "تأمین‌کننده‌ی اصلی" in html
    assert f'data-swap="offer-{offer.pk}-action"' in html
    product_url = reverse("admin:catalog_product_change", args=[plan.product_id])
    details = next(h for h in hrefs(html) if h.startswith(product_url))
    assert parse_qs(urlsplit(details).query)["return_to"] == [f"{list_url}#offer-{offer.pk}"]


def test_a_second_press_links_once_and_says_so(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    data = {"supplier_item_id": offer.pk, "plan_id": plan.pk, "offer_page": "1"}
    client.post(reverse(CREATE), data, headers=FRAGMENT)
    again = client.post(reverse(CREATE), data, headers=FRAGMENT)
    assert PlanSupplierLink.objects.filter(plan=plan, supplier_item=offer).count() == 1
    assert 'role="alert"' in body(again)
    assert "این پیشنهاد قبلاً به این پلن متصل شده است." in body(again)
    # The panel still shows the link the first press made.
    assert body(again).count('class="link-card"') == 1


def test_the_panel_confirms_reorders_and_removes_links(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    first = supplier_watch.add_plan_link(plan.pk, offer.pk)
    backup_offer = _offer("backup", key="sup_b", name="ChatGPT Plus 1M backup")
    backup = supplier_watch.add_plan_link(plan.pk, backup_offer.pk)
    here = {"offer_page": "1", "supplier_item_id": backup_offer.pk}

    # Confirming sends back what was compared, so nothing unseen is confirmed.
    panel = body(client.get(offer_url(backup_offer), headers=FRAGMENT))
    verify = link_url("verify", backup)
    fingerprints = {
        name: field(panel, name, within=verify)
        for name in ("expected_offer_fingerprint", "expected_promise_fingerprint")
    }
    confirmed = client.post(verify, here | fingerprints, headers=FRAGMENT)
    assert "هم‌خوانی مشخصات این پیشنهاد با پلن تأیید شد." in body(confirmed)
    assert "تأییدشده" in body(confirmed)
    backup.refresh_from_db()
    assert backup.verified_at is not None and backup.verified_by_id == owner.pk

    assert "تأمین‌کننده‌ی جایگزین پلن" in body(confirmed)
    chosen = client.post(link_url("primary", backup), here, headers=FRAGMENT)
    assert "تأمین‌کننده‌ی اصلی پلن" in body(chosen)
    backup.refresh_from_db()
    first.refresh_from_db()
    assert (backup.priority, first.priority) == (1, 2)

    moved = client.post(link_url("move", backup), here | {"direction": "down"}, headers=FRAGMENT)
    assert moved.headers["X-Panel-Fragment"] == "1"
    backup.refresh_from_db()
    assert backup.priority == 2

    removed = client.post(link_url("remove", backup), here, headers=FRAGMENT)
    assert "اتصال تأمین‌کننده حذف شد." in body(removed)
    assert not PlanSupplierLink.objects.filter(pk=backup.pk).exists()
    # The offer is free again, so its panel asks which plan it is for.
    assert f'name="plan_id" value="{plan.pk}"' in body(removed)

    # Removed in another tab meanwhile: the panel says so and still shows the offer.
    gone = client.post(link_url("remove", backup.pk), here, headers=FRAGMENT)
    assert gone.headers["X-Panel-Fragment"] == "1"
    assert 'role="alert"' in body(gone)
    assert backup_offer.product_id in body(gone)


def test_a_comparison_that_changed_meanwhile_is_shown_again_and_not_confirmed(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    link = supplier_watch.add_plan_link(plan.pk, offer.pk)
    verify = link_url("verify", link)
    panel = body(client.get(offer_url(offer), headers=FRAGMENT))
    seen = {
        name: field(panel, name, within=verify)
        for name in ("expected_offer_fingerprint", "expected_promise_fingerprint")
    }
    offer.name = "ChatGPT Plus 7 days"
    offer.warranty_bucket = "none"
    offer.warranty_min_days = 0
    offer.save()
    answer = client.post(
        verify, seen | {"offer_page": "1", "supplier_item_id": offer.pk}, headers=FRAGMENT
    )
    assert "مقایسه‌ی جدید را ببینید و دوباره تأیید کنید." in body(answer)
    link.refresh_from_db()
    assert link.verified_at is None
    assert field(body(answer), "expected_offer_fingerprint", within=verify) != (
        seen["expected_offer_fingerprint"]
    )


def test_a_mismatch_names_the_problem_and_offers_the_two_ways_out(
    client: Client, owner: User, offer: SupplierItem
) -> None:
    on_customers_account = _make_plan(delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT)
    link = supplier_watch.add_plan_link(on_customers_account.pk, offer.pk)
    html = body(client.get(offer_url(offer)))
    assert link_url("verify", link) not in html, "what cannot be confirmed has no button for it"
    assert "تا این مشکل هست، تأیید ممکن نیست" in html
    assert offers_url(plan=on_customers_account.pk) in hrefs(html)


# ------------------------------------------------------------------- a plan in hand


def test_a_plan_in_hand_searches_its_name_and_weighs_each_offer(
    client: Client, owner: User
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(sale_price=1_000_000)
    cheap = _offer("cheap", price="4.0000", usd_price="4.0000")
    dear = _offer("dear", price="12.5000", usd_price="12.5000", name="ChatGPT Plus dear 1M")
    _offer("else", name="Spotify 1M")
    response = client.get(offers_url(plan=plan.pk))
    assert names(response) == [cheap.name, dear.name]
    html = body(response)
    assert "انتخاب تأمین‌کننده برای" in html
    margins = {
        offer["name"]: (offer["margin"], offer["loss"]) for offer in response.context["offers"]
    }
    assert margins == {cheap.name: (600_000, 0), dear.name: (-250_000, 250_000)}
    assert "۶۰۰,۰۰۰ تومان" in html and "۲۵۰,۰۰۰ تومان" in html
    # One press links from the row, and the plan stays in hand.
    assert field(html, "plan_id", within=reverse(CREATE)) == str(plan.pk)

    # Clearing the plan's own search is written down, or the plan would bring it back.
    everything = client.get(offers_url(plan=plan.pk, q=""))
    assert everything.context["matched_count"] == 3
    assert parse_qs(urlsplit(everything.context["list_url"]).query, keep_blank_values=True) == {
        "plan": [str(plan.pk)],
        "q": [""],
    }


def test_a_plan_in_hand_leads_to_the_next_one_until_none_is_left(
    client: Client, owner: User, offer: SupplierItem
) -> None:
    first, second = _make_plan(slug="chatgpt-a"), _make_plan(slug="chatgpt-b")
    bar = client.get(offers_url(plan=first.pk)).context["plan_bar"]
    assert (bar["next_plan"], bar["remaining"], bar["suppliers"]) == (second, 1, [])

    linked = client.post(
        reverse(CREATE),
        {
            "supplier_item_id": offer.pk,
            "plan_id": first.pk,
            "plan_mode": first.pk,
            "offer_page": "1",
            "next": offers_url(plan=first.pk),
        },
        headers=FRAGMENT,
    )
    html = body(linked)
    assert 'data-swap="supply-plan-bar"' in html
    assert "پلن بعدی بدون تأمین‌کننده" in html
    assert "Supplier sup_a" in html[html.index('data-swap="supply-plan-bar"') :]
    assert any(h.startswith(offers_url(plan=second.pk)) for h in hrefs(html))

    supplier_watch.add_plan_link(second.pk, offer.pk)
    done = client.get(offers_url(plan=second.pk))
    assert done.context["plan_bar"]["next_plan"] is None
    assert "پلن دیگری بدون تأمین‌کننده نمانده است" in body(done)
    # The row names the plan in hand first, not the one that comes first by name.
    row = done.context["offers"][0]["action"]
    assert row["first_link"]["plan_id"] == second.pk and row["more_links"] == 1


def test_finishing_a_plan_leads_back_to_the_page_that_asked_for_it(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    plain = client.get(offers_url(plan=plan.pk)).context["plan_bar"]
    assert plain["done_url"] == offers_url()
    asked_from = reverse("admin:catalog_product_change", args=[plan.product_id])
    bar = client.get(offers_url(plan=plan.pk, return_to=asked_from)).context["plan_bar"]
    assert bar["done_url"] == asked_from
    for bad in OTHER_HOSTS:
        bar = client.get(offers_url(plan=plan.pk, return_to=bad)).context["plan_bar"]
        assert bar["done_url"] == offers_url(), bad


# ----------------------------------------------------------- offers and suppliers gone wrong


def test_an_offer_out_of_the_suppliers_list_is_readable_and_cannot_be_linked(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    supplier_watch.add_plan_link(plan.pk, offer.pk)
    other_plan = _make_plan(slug="second-plan")
    offer.is_active = False
    offer.save()
    assert names(client.get(offers_url())) == []
    html = body(client.get(offer_url(offer)))
    assert "این پیشنهاد دیگر در فهرست تأمین‌کننده نیست" in html
    assert "برای پلن زیر پیشنهاد دیگری انتخاب کنید." in html
    assert f'action="{reverse(CREATE)}"' not in html and "data-plan-search" not in html

    refused = client.post(
        reverse(CREATE),
        {"supplier_item_id": offer.pk, "plan_id": other_plan.pk, "offer_page": "1"},
        headers=FRAGMENT,
    )
    assert 'role="alert"' in body(refused)
    assert not PlanSupplierLink.objects.filter(plan=other_plan).exists()


def test_missing_offers_plans_and_links_are_answered_without_an_error_page(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    missing = reverse("admin:catalog_product_supplier_offer", kwargs={"item_id": 999_999})
    assert client.get(missing).status_code == 404
    for data in (
        {"plan_id": plan.pk, "supplier_item_id": 999_999},
        {"plan_id": 999_999, "supplier_item_id": offer.pk},
        {"plan_id": "x", "supplier_item_id": offer.pk},
        {"plan_id": "", "supplier_item_id": ""},
        {},
    ):
        answer = client.post(reverse(CREATE), {**data, "offer_page": "1"}, follow=True)
        assert answer.status_code == 200, data
        assert PlanSupplierLink.objects.count() == 0
    for action in ("verify", "primary", "move", "remove"):
        answer = client.post(link_url(action, 999_999), {"offer_page": "1"}, follow=True)
        assert answer.status_code == 200, action


@pytest.mark.parametrize(
    ("state", "shown"),
    [
        ({"last_error_code": "upstream_error"}, "تأییدنشده (خطای آخرین به‌روزرسانی)"),
        ({"fetched_at": "old"}, "قدیمی"),
        ({}, ""),
    ],
)
def test_an_offer_says_when_its_supplier_is_stale_or_failing(
    client: Client, owner: User, state: dict[str, Any], shown: str
) -> None:
    if state.get("fetched_at") == "old":
        state = {"fetched_at": timezone.now() - datetime.timedelta(days=2)}
    item = _offer(**state)
    SupplierSnapshot.objects.update(items_synced_at=timezone.now())
    label = supplier_offers_admin.decorate_offer(
        item, rate=None, now=timezone.now(), with_description=False
    )
    stale = client.get(offers_url()).context["stale_count"]
    for url in (offers_url(), offer_url(item)):
        html = body(client.get(url))
        limits = re.findall(r'<li class="offer__fact--limit">([^<]*)</li>', html)
        if shown:
            assert limits == [str(label["freshness_label"])], url
        else:
            assert limits == [], url
    assert stale == (1 if shown else 0)


def test_the_cost_and_the_profit_say_why_they_are_missing(client: Client, owner: User) -> None:
    plan = _make_plan()
    dollars, roubles = _offer("usd"), _offer(
        "rub", currency="RUB", usd_price=None, price="277.0000", name="ChatGPT Plus RUB"
    )
    for item in (dollars, roubles):
        supplier_watch.add_plan_link(plan.pk, item.pk)
    assert "نرخ تتر را ثبت کنید" in body(client.get(offer_url(dollars)))
    assert "ثبت نشده" in body(client.get(offers_url()))
    supplier_feed.save_shared_usdt_rate(290_000)
    with_rate = body(client.get(offer_url(dollars)))
    assert "نرخ تتر را ثبت کنید" not in with_rate and "data-supplier-margin" in with_rate
    # No rate helps a price in another currency, so the page does not ask for one.
    other_currency = body(client.get(offer_url(roubles)))
    assert "277 RUB" in other_currency
    assert "به دلار یا تتر نیست" in other_currency
    assert "data-supplier-margin" not in other_currency


def test_empty_lists_say_why_they_are_empty_and_how_to_leave(client: Client, owner: User) -> None:
    nothing = body(client.get(offers_url()))
    assert "هنوز پیشنهادی از تأمین‌کننده‌ها دریافت نشده است" in nothing
    SupplierSnapshot.objects.create(key="quiet", display_name="Quiet Shop")
    quiet = body(client.get(supplier_url("quiet")))
    assert "data-offer-filters" not in quiet, "there is nothing to filter yet"
    assert "این تأمین‌کننده پیشنهادی ندارد" in quiet

    plan = _make_plan()
    _offer(name="Spotify 1M")
    filtered = body(client.get(offers_url(q="nothing like this")))
    assert "پیشنهادی با این فیلترها پیدا نکردیم." in filtered
    assert offers_url() in hrefs(filtered)
    for_plan = body(client.get(offers_url(plan=plan.pk)))
    assert "تأمین‌کننده‌ها پیشنهادی با این جستجو برای" in for_plan


# -------------------------------------------------------------------- who may, and to where


def _every_request(plan: Plan, offer: SupplierItem, link: PlanSupplierLink) -> Iterator[Any]:
    for headers in ({}, FRAGMENT):
        yield "get", offers_url(), {}, headers
        yield "get", offers_url(plan=plan.pk), {}, headers
        yield "get", supplier_url(), {}, headers
        yield "get", offer_url(offer), {}, headers
        yield "post", reverse(CREATE), {"supplier_item_id": offer.pk, "plan_id": plan.pk}, headers
        for action in ("verify", "primary", "move", "remove"):
            yield "post", link_url(action, link), {"offer_page": "1", "direction": "up"}, headers


def test_staff_who_are_not_the_owner_are_refused_everywhere(
    client: Client, plan: Plan, offer: SupplierItem
) -> None:
    link = supplier_watch.add_plan_link(plan.pk, offer.pk)
    clerk = User.objects.create_user("clerk@example.test", is_staff=True)
    # Every catalogue permission there is, and still not the suppliers' prices.
    clerk.user_permissions.set(Permission.objects.filter(content_type__app_label="catalog"))
    client.force_login(clerk)
    for method, url, data, headers in _every_request(plan, offer, link):
        answer = getattr(client, method)(url, data, headers=headers)
        assert answer.status_code == 403, (method, url)
        assert "X-Panel-Fragment" not in answer.headers
        assert offer.name not in body(answer)
    link.refresh_from_db()
    assert link.verified_at is None


def test_signed_out_requests_get_the_login_page_and_never_a_part(
    client: Client, plan: Plan, offer: SupplierItem
) -> None:
    link = supplier_watch.add_plan_link(plan.pk, offer.pk)
    for method, url, data, headers in _every_request(plan, offer, link):
        answer = getattr(client, method)(url, data, headers=headers)
        assert answer.status_code == 302, (method, url)
        assert urlsplit(answer["Location"]).path == reverse("admin:login")
        # The script swaps only what carries the header, so it goes to the login page.
        assert "X-Panel-Fragment" not in answer.headers
    assert PlanSupplierLink.objects.filter(pk=link.pk).exists()


def test_the_wrong_method_changes_nothing(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    link = supplier_watch.add_plan_link(plan.pk, offer.pk)
    assert client.get(reverse(CREATE)).status_code == 405
    for action in ("verify", "primary", "move", "remove"):
        assert client.get(link_url(action, link)).status_code == 405
    assert client.post(offers_url()).status_code == 405
    assert client.post(offer_url(offer)).status_code == 405
    assert PlanSupplierLink.objects.filter(pk=link.pk).exists()


def test_links_are_only_made_with_the_forms_own_token(plan: Plan, offer: SupplierItem) -> None:
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(User.objects.create_superuser("strict@example.test"))
    answer = strict.post(
        reverse(CREATE),
        {"supplier_item_id": offer.pk, "plan_id": plan.pk, "offer_page": "1"},
        headers=FRAGMENT,
    )
    assert answer.status_code == 403
    assert not PlanSupplierLink.objects.exists()


@pytest.mark.parametrize("bad", OTHER_HOSTS)
def test_the_way_back_never_leaves_the_supply_pages(
    client: Client, owner: User, plan: Plan, offer: SupplierItem, bad: str
) -> None:
    page = body(client.get(offer_url(offer, next=bad)))
    assert bad not in hrefs(page) and "evil.example" not in page
    assert offers_url() in hrefs(page)
    posted = client.post(
        reverse(CREATE),
        {"supplier_item_id": offer.pk, "plan_id": plan.pk, "offer_page": "1", "next": bad},
    )
    assert urlsplit(posted["Location"]).path == offer_url(offer)
    assert "evil" not in posted["Location"] and "next=" not in posted["Location"]
    # From a plan's page the answer is that plan's page, whatever the field says.
    link = PlanSupplierLink.objects.get(plan=plan)
    removed = client.post(link_url("remove", link), {"next": bad, "return_to": bad})
    assert urlsplit(removed["Location"]).path == reverse(
        "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
    )
    assert "evil" not in removed["Location"] and "return_to" not in removed["Location"]


# --------------------------------------------------------------------------- the words


def test_the_suppliers_own_text_never_becomes_markup(
    client: Client, owner: User, plan: Plan
) -> None:
    item = _offer(
        "<img src=x onerror=alert(1)>",
        name="<script>alert(1)</script> ChatGPT",
        description="</div><script>alert(2)</script> Гарантия 28 дней \N{WRAPPED PRESENT}",
    )
    SupplierSnapshot.objects.update(display_name="<b>Shop</b> & Co")
    supplier_watch.add_plan_link(plan.pk, item.pk)
    for url, headers in (
        (offers_url(q="<script>"), {}),
        (offers_url(supplier="sup_a", plan=plan.pk, q=""), {}),
        (offer_url(item), {}),
        (offer_url(item), FRAGMENT),
        (offer_url(item, plan_q="<script>alert(3)</script>"), {}),
    ):
        html = body(client.get(url, headers=headers))
        for payload in ("<script>alert", "<img src=x", "<b>Shop"):
            assert payload not in html, (url, payload)
    assert "Гарантия 28 дней \N{WRAPPED PRESENT}" in body(client.get(offer_url(item)))


def test_the_english_side_reads_left_to_right_with_latin_digits(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    supplier_watch.add_plan_link(plan.pk, offer.pk)
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    for url in (offers_url(), supplier_url(), offer_url(offer), offers_url(plan=plan.pk, q="")):
        html = body(client.get(url))
        assert '<html lang="en" dir="ltr"' in html
        assert "1,977,800 toman" in html, url
        assert "۱,۹۷۷" not in html, url
