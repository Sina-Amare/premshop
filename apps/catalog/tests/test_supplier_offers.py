"""The offers list and one offer's panel: filters in the address, linking an offer to a plan
and acting on the link, always as an ordinary page and as the part a script asks for."""

from __future__ import annotations

import datetime
import re
from collections.abc import Iterator
from decimal import Decimal
from html import unescape
from itertools import pairwise
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.conf import settings
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from apps.accounts.models import User
from apps.catalog import supplier_admin, supplier_feed, supplier_offers_admin, supplier_watch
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


def _needs_an_email(product_id: str = "offer-1", **kwargs: Any) -> SupplierItem:
    """An offer that waits for the operator's word on a plan of the shop's own ready account."""
    return _offer(product_id, purchase_requirements={"customer_email": True}, **kwargs)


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
    # Each says which filter it belongs to: «موجود» alone could be any of three.
    assert "موجودی: موجود با تعداد مشخص" in chips and "جستجو: 1M" in chips
    without_price = parse_qs(urlsplit(chips["قیمت: تا ۱۰ دلار"]).query)
    assert without_price == {k: v for k, v in listing.items() if k != "max_usd"}
    without_supplier = parse_qs(urlsplit(chips["تأمین‌کننده: Supplier sup_b"]).query)
    assert without_supplier["supplier"] == ["sup_a"]
    assert names(client.get(chips["قیمت: تا ۱۰ دلار"])) == ["ChatGPT Plus 1M", "Claude Pro 1M"]


def test_delivery_types_are_named_and_a_code_nobody_named_is_never_shown(
    client: Client, owner: User
) -> None:
    offers = {
        code: _offer(f"o{number}", name=f"ChatGPT {number}", product_type=code)
        for number, code in enumerate(("upgrade", "admin_ultra_invite", "zz_new_code", "zz_other"))
    }
    page = client.get(offers_url())
    html = body(page)
    for code in offers:
        assert f">{code}<" not in html, code
    choices = dict(re.findall(r'<option value="([^"]*)"[^>]*>([^<]*)</option>', _type_list(html)))
    assert choices["upgrade"].strip() == "ارتقای اکانت"
    assert choices["admin_ultra_invite"].strip() == "دعوت به اکانت Ultra"
    # Every code without a name is behind one choice, which finds them all.
    assert list(choices.values()).count("سایر") == 1
    other = next(value for value, label in choices.items() if label == "سایر")
    assert set(names(client.get(offers_url(type=other)))) == {
        offers["zz_new_code"].name,
        offers["zz_other"].name,
    }
    panel = body(client.get(offer_url(offers["zz_new_code"]), headers=FRAGMENT))
    assert "zz_new_code" not in panel


def _type_list(html: str) -> str:
    return html.split('name="type"', 1)[1].split("</select>", 1)[0]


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
    # One section alone: several are shown one under another, whatever sells the most.
    SupplierItem.objects.update(section_key="chatgpt")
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
    assert "ChatGPT Plus" in body(linked) and "آماده" in body(linked)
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
        for answer in (page, part):
            # Both say that the list is narrowed, and count the sections among what is left.
            assert "۱ پیشنهاد پیدا شد" in body(answer)
            assert [(cell["key"], cell["count"]) for cell in answer.context["sections"]] == [
                ("all", 1),
                ("claude", 1),
            ]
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


# ------------------------------------------------------------- the sections of the offers


@pytest.fixture
def sections(owner: User) -> dict[str, int]:
    """Two suppliers' offers in three sections, more of one of them than its first rows show."""
    amounts = {"chatgpt": 7, "google_ai": 2, "other": 3}
    for key, amount in amounts.items():
        for number in range(amount):
            item = _offer(
                f"{key}-{number}",
                key="sup_b" if number % 2 else "sup_a",
                name=f"{key} {number}",
                price=f"{number + 2}.0000",
                usd_price=f"{number + 2}.0000",
                sold=100 - number,
                stock_status="out_of_stock" if number == 0 else "in_stock",
                available=0 if number == 0 else 4,
            )
            SupplierItem.objects.filter(pk=item.pk).update(section_key=key)
    return amounts


def test_a_board_names_every_section_with_its_count_and_opens_it(
    client: Client, sections: dict[str, int]
) -> None:
    page = client.get(offers_url(linked="unlinked"))
    board = page.context["sections"]
    assert [(str(cell["label"]), cell["count"]) for cell in board] == [
        ("همه", 12),
        ("ChatGPT", 7),
        ("Gemini و Veo", 2),
        ("سایر", 3),
    ]
    assert [cell["key"] for cell in board if cell["active"]] == ["all"]
    # A section keeps the other filters, and «همه» leads back out of it.
    gemini = client.get(board[2]["href"])
    assert set(names(gemini)) == {"google_ai 0", "google_ai 1"}
    assert gemini.context["filters"]["linked"] == "unlinked"
    assert [cell["key"] for cell in gemini.context["sections"] if cell["active"]] == ["google_ai"]
    everything = gemini.context["sections"][0]["href"]
    assert everything == offers_url(linked="unlinked", section="all")
    assert len(names(client.get(everything))) == 12
    assert body(gemini).count('aria-current="true"') == 1


def test_the_whole_list_shows_the_first_offers_of_each_section_and_other_last(
    client: Client, sections: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A list that fits one page is shown whole, under the same headings.
    whole = client.get(offers_url()).context["groups"]
    assert [len(group["offers"]) for group in whole] == list(sections.values())
    monkeypatch.setattr(supplier_offers_admin, "PAGE_SIZE", 10)
    page = client.get(offers_url())
    groups = page.context["groups"]
    rows = supplier_offers_admin.SECTION_ROWS
    assert [(group["key"], len(group["offers"])) for group in groups] == [
        ("chatgpt", rows),
        ("google_ai", 2),
        ("other", 3),
    ]
    # What sells most comes first in each; what cannot be bought now comes last.
    assert [offer["name"] for offer in groups[0]["offers"]][:2] == ["chatgpt 1", "chatgpt 2"]
    first = groups[0]
    assert (first["count"], first["in_stock"], first["lowest"]) == (7, 6, "\u2066$3.00\u2069")
    # A supplier's trial entry costs nothing and is nobody's lowest price.
    SupplierItem.objects.filter(name="chatgpt 1").update(usd_equivalent_price=0)
    assert client.get(offers_url()).context["groups"][0]["lowest"] == "\u2066$4.00\u2069"
    html = body(page)
    # The rows below count units, so the head says what it counts.
    assert "۶ پیشنهاد موجود" in html
    assert "مشاهده‌ی همه‌ی ۷ پیشنهاد" in html and "مشاهده‌ی همه‌ی ۳ پیشنهاد" not in html
    assert first["href"] in hrefs(html)
    # Nothing narrows this list, so it does not claim to have found something.
    assert not page.context["narrowed"] and "پیدا شد" not in html


def test_a_section_that_a_refresh_empties_while_the_page_is_built_breaks_nothing(
    client: Client, sections: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supplier_feed, "stock_by_section", lambda offers: {})
    page = client.get(offers_url())
    assert page.status_code == 200
    assert {(group["in_stock"], group["lowest"]) for group in page.context["groups"]} == {(0, "")}


def test_one_section_is_a_plain_list_with_numbered_pages(
    client: Client, sections: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supplier_offers_admin, "PAGE_SIZE", 3)
    page = client.get(offers_url(section="chatgpt", page="2"))
    assert page.context["groups"] == [] and len(names(page)) == 3
    pages = body(page).split('class="list-pages"', 1)[1].split("</nav>", 1)[0]
    assert '<span aria-current="page">۲</span>' in pages
    assert [parse_qs(urlsplit(href).query)["page"] for href in hrefs(pages)] == [
        ["1"],
        ["1"],
        ["3"],
        ["3"],
    ]
    assert "۷ پیشنهاد پیدا شد" in body(page)


def test_a_suppliers_sections_open_and_close_and_none_is_cut_in_half(
    client: Client, sections: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supplier_offers_admin, "OPEN_AT_ONCE", 4)
    monkeypatch.setattr(supplier_offers_admin, "PAGE_SIZE", 4)

    def shown(**query: Any) -> dict[str, tuple[bool, int]]:
        groups = client.get(supplier_url(**query)).context["groups"]
        return {group["key"]: (group["is_open"], len(group["offers"])) for group in groups}

    # The first is open and whole; the others name their rows' address instead of the rows.
    assert shown() == {"chatgpt": (True, 4), "google_ai": (False, 0), "other": (False, 0)}
    page = client.get(supplier_url())
    html = body(page)
    assert html.count('<details class="offer-group"') == 3
    assert unescape(re.findall(r'data-offer-rows="([^"]*)"', html)[-1]) == supplier_url(
        open="other"
    )
    # Without a script the same addresses are links: all of them, none, or a section by itself.
    folds = page.context["folds"]
    assert folds["open_url"] in hrefs(html) and folds["close_url"] in hrefs(html)
    assert shown(open="all") == {"chatgpt": (True, 4), "google_ai": (True, 1), "other": (True, 2)}
    assert shown(open="") == {"chatgpt": (False, 0), "google_ai": (False, 0), "other": (False, 0)}
    assert shown(open="other") == {
        "chatgpt": (False, 0),
        "google_ai": (False, 0),
        "other": (True, 2),
    }
    # A list this short needs no closed sections.
    monkeypatch.setattr(supplier_offers_admin, "OPEN_AT_ONCE", 24)
    assert shown() == {"chatgpt": (True, 4), "google_ai": (True, 1), "other": (True, 2)}


def test_more_sections_and_more_offers_ask_the_database_no_more_often(
    client: Client, sections: dict[str, int]
) -> None:
    urls = (offers_url(), supplier_url(), supplier_url(open="all"), supplier_url(q="chatgpt"))
    for url in urls:
        client.get(url)
    few = {url: len(_queries(client, url)) for url in urls}
    for key in ("claude", "grok", "design", "vpn"):
        for number in range(9):
            item = _offer(f"{key}-{number}", name=f"{key} chatgpt {number}")
            SupplierItem.objects.filter(pk=item.pk).update(section_key=key)
    for url in urls:
        # The first request after a supplier's list changed writes down that it was read.
        client.get(url)
        assert len(_queries(client, url)) <= few[url], url


def test_whatever_narrows_the_list_gives_one_list_from_the_cheapest(
    client: Client, sections: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filter used to leave the first rows of every section, and no way to compare them all."""
    assert client.get(offers_url()).context["groups"]
    monkeypatch.setattr(supplier_offers_admin, "PAGE_SIZE", 5)
    for query in (
        {"section": "all"},
        {"linked": "unlinked"},
        {"max_usd": "50"},
        {"supplier": ["sup_a", "sup_b"]},
    ):
        found: list[tuple[bool, Decimal]] = []
        for page in (1, 2, 3):
            answer = client.get(offers_url(**query, page=page))
            assert answer.context["groups"] == [], query
            found += [
                (offer["stock_status"] == "out_of_stock", Decimal(offer["usd_equivalent_price"]))
                for offer in answer.context["offers"]
            ]
        # In stock first and then by price, over the pages and across sections and suppliers.
        assert len(found) == 12 and found == sorted(found), query


def test_offers_in_other_currencies_are_placed_by_their_rate_in_every_order(
    client: Client, owner: User
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    _offer("a", name="dollar low", price="2.0000", usd_price="2.0000", available=3)
    _offer("b", name="dollar high", price="9.0000", usd_price="9.0000", available=1)
    _offer("c", name="rouble", currency="RUB", price="450.0000", usd_price="5.0000", available=7)
    _offer("d", name="dong", currency="VND", price="99.0000", usd_price=None, available=5)
    # A supplier's trial entry is not the cheapest offer.
    _offer("e", name="zero", price="0.0000", usd_price="0.0000", available=4)
    cheapest = ["dollar low", "rouble", "dollar high", "zero", "dong"]
    assert names(client.get(offers_url(section="all"))) == cheapest
    assert names(client.get(offers_url(sort="price_asc"))) == cheapest
    assert names(client.get(offers_url(sort="price_desc"))) == [
        "dollar high",
        "rouble",
        "dollar low",
        "zero",
        "dong",
    ]
    assert names(client.get(offers_url(sort="stock"))) == [
        "rouble",
        "dong",
        "zero",
        "dollar low",
        "dollar high",
    ]
    # A price limit is in dollars, so what has none is not inside it.
    assert names(client.get(offers_url(max_usd="6"))) == ["dollar low", "rouble", "zero"]


def test_offers_are_filtered_by_their_length(client: Client, owner: User) -> None:
    lengths = {"number": 30, "label": None, "name 1 month": None, "year": 365, "unnamed": None}
    for name, days in lengths.items():
        item = _offer(name, name=name)
        label = "1 month" if name == "label" else ""
        SupplierItem.objects.filter(pk=item.pk).update(duration_days=days, duration_label=label)
    page = client.get(offers_url(length="month"))
    assert set(names(page)) == {"number", "label", "name 1 month"}
    assert {offer["length"] for offer in page.context["offers"]} == {"\u2068۱ ماه\u2069"}
    (chip,) = page.context["chips"]
    assert chip["label"] == "مدت: ۱ ماه"
    assert len(names(client.get(chip["href"]))) == 5
    assert names(client.get(offers_url(length="year"))) == ["year"]
    assert names(client.get(offers_url(length="unknown"))) == ["unnamed"]
    # An answer the list does not know changes nothing.
    assert len(names(client.get(offers_url(length="nonsense")))) == 5
    # One supplier's own list takes the same filter.
    assert set(names(client.get(supplier_url(length="year")))) == {"year"}


def test_picked_offers_stand_alone_beside_each_other(
    client: Client, owner: User, three_offers: dict[str, SupplierItem]
) -> None:
    everything = body(client.get(offers_url(section="all")))
    for item in three_offers.values():
        assert f'name="pick" value="{item.pk}" form="offer-pick"' in everything
    picked = [three_offers["claude"].pk, three_offers["chat"].pk]
    # The form sends a box for each; the address then holds them in one value.
    page = client.get(offers_url(pick=picked))
    assert names(page) == ["ChatGPT Plus 1M", "Claude Pro 1M"]
    assert names(client.get(page.context["list_url"])) == names(page)
    (chip,) = page.context["chips"]
    assert len(names(client.get(chip["href"]))) == 3
    assert 'form="offer-pick"' not in body(page), "what is picked already has no box"
    for nonsense in ("x", "-1", "9" * 30, "1,,2;3"):
        assert client.get(offers_url(pick=nonsense)).status_code == 200


def test_the_suppliers_pages_lead_to_this_list(
    client: Client, owner: User, three_offers: dict[str, SupplierItem]
) -> None:
    suppliers = body(client.get(reverse("admin:catalog_product_supplier")))
    assert offers_url() in hrefs(suppliers.split("supply-head", 1)[1])
    own = offers_url(supplier="sup_b")
    assert own in hrefs(body(client.get(supplier_url("sup_b"))))
    assert names(client.get(own)) == ["Claude Pro 1M"]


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
    assert "تأمین‌کننده‌ی اصلی" in html and f"{list_url}#offer-{offer.pk}" in hrefs(html)
    product_url = reverse("admin:catalog_product_change", args=[plan.product_id])
    details = next(h for h in hrefs(html) if h.startswith(product_url))
    back = parse_qs(urlsplit(details).query)["return_to"][0]
    assert back == f"{list_url}#offer-{offer.pk}"
    # The address the product page gets is one it accepts and shows.
    assert f'href="{list_url.replace("&", "&amp;")}#offer-{offer.pk}"' in body(client.get(details))


def test_an_offer_opened_from_a_plan_leads_back_to_it_after_every_action(
    client: Client, owner: User, plan: Plan
) -> None:
    offer = _needs_an_email()
    link = supplier_watch.add_plan_link(plan.pk, offer.pk)
    plan_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk})
    review = client.get(plan_url)
    card = review.context["link_cards"][0]
    way_back = f"{plan_url}#link-{link.pk}"
    for key in ("offer_url", "supplier_url"):
        page = client.get(card[key])
        assert way_back in hrefs(body(page)), key
        assert page.context["back_url"] == way_back

    page = body(client.get(card["offer_url"]))
    verify = link_url("verify", link)
    sent = {
        name: field(page, name, within=verify)
        for name in ("expected_offer_fingerprint", "expected_promise_fingerprint", "return_to")
    }
    answer = client.post(verify, {**sent, "offer_page": "1", "next": ""})
    link.refresh_from_db()
    assert link.verified_at is not None
    assert client.get(answer["Location"]).context["back_url"] == way_back
    # An address outside the panel is never taken for the way back.
    for target in OTHER_HOSTS:
        foreign = client.get(offer_url(offer), {"return_to": target})
        assert foreign.context["back_url"] == offers_url()


def test_a_supplier_opened_from_a_list_leads_back_to_its_row_and_keeps_that(
    client: Client, owner: User, offer: SupplierItem
) -> None:
    list_url = client.get(offers_url(q="chatgpt")).context["list_url"]
    row = client.get(list_url).context["offers"][0]
    way_back = f"{list_url}#offer-{offer.pk}"
    page = client.get(row["supplier_detail_url"])
    assert page.context["back_url"] == way_back
    # The filters of the supplier's own list, and taking them all off, leave it standing.
    filtered = client.get(supplier_url(q="nothing", return_to=way_back))
    assert filtered.context["back_url"] == way_back
    assert parse_qs(urlsplit(filtered.context["clear_url"]).query)["return_to"] == [way_back]
    assert client.get(supplier_url()).context["back_url"] == reverse(
        "admin:catalog_product_supplier"
    )


def test_a_description_sent_with_message_marks_reads_as_text(
    client: Client, owner: User, plan: Plan
) -> None:
    sent = (
        '<b>Rules</b> &amp; <tg-emoji emoji-id="5">!</tg-emoji> a < b\n'
        '<a href="https://pay.example/close">Close it</a> <a href="https://2fa.example">'
        "https://2fa.example</a> &lt;script&gt;alert(1)&lt;/script&gt; <script>x</script>"
    )
    offer = _offer(description=sent)
    html = body(client.get(offer_url(offer)))
    shown = html[html.index("offer-panel__description") :]
    shown = shown[: shown.index("</")]
    assert unescape(shown.split(">", 1)[1]) == (
        "Rules & ! a < b\nClose it (https://pay.example/close) https://2fa.example "
        "<script>alert(1)</script> <script>x</script>"
    )
    assert "<script>alert(1)" not in html and "<script>x" not in html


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


def test_a_product_the_supplier_has_put_in_its_place_is_not_linked_unseen(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    """The supplier can give the number of an offer to another product while the page is open."""
    sent = 'name="offer_name" value="%s"'
    for page in (offers_url(plan=plan.pk), offer_url(offer, plan=plan.pk), offer_url(offer)):
        assert sent % offer.name in body(client.get(page)), page
    SupplierItem.objects.filter(pk=offer.pk).update(name="Netflix Basic 1 month")
    data = {"plan_id": plan.pk, "supplier_item_id": offer.pk, "offer_page": "1"}
    data |= {"plan_mode": plan.pk}
    answer = client.post(reverse(CREATE), {**data, "offer_name": offer.name}, headers=FRAGMENT)
    assert "به «\u2068Netflix Basic 1 month\u2069» تغییر کرده است" in body(answer)
    assert not PlanSupplierLink.objects.exists()
    # The answer carries the new name, so the second press means it.
    assert sent % "Netflix Basic 1 month" in body(answer)
    client.post(reverse(CREATE), {**data, "offer_name": "Netflix  Basic 1 month"}, headers=FRAGMENT)
    assert PlanSupplierLink.objects.get().supplier_item_id == offer.pk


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
    supplier_feed.save_shared_usdt_rate(100_000)
    first = supplier_watch.add_plan_link(plan.pk, offer.pk)
    backup_offer = _needs_an_email("backup", key="sup_b", name="ChatGPT Plus 1M backup")
    backup = supplier_watch.add_plan_link(plan.pk, backup_offer.pk)
    here = {"offer_page": "1", "supplier_item_id": backup_offer.pk}

    # Confirming sends back what was compared, so nothing unseen is confirmed.
    panel = body(client.get(offer_url(backup_offer), headers=FRAGMENT))
    verify = link_url("verify", backup)
    assert panel.count(f'action="{verify}"') == 1
    assert panel.count("پلن از مشتری اطلاعاتی نمی‌گیرد") == 1, "what differs stands in one place"
    fingerprints = {
        name: field(panel, name, within=verify)
        for name in ("expected_offer_fingerprint", "expected_promise_fingerprint")
    }
    confirmed = client.post(verify, here | fingerprints, headers=FRAGMENT)
    assert "پیشنهاد برای این پلن تأیید شد." in body(confirmed)
    assert '<span class="panel-pill" data-tone="done">آماده</span>' in body(confirmed)
    backup.refresh_from_db()
    assert backup.verified_at is not None and backup.verified_by_id == owner.pk
    assert verify not in body(confirmed)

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
    client: Client, owner: User, plan: Plan
) -> None:
    offer = _needs_an_email()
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


def test_an_offer_that_cannot_supply_a_plan_says_why_and_leads_to_the_others(
    client: Client, owner: User, plan: Plan
) -> None:
    offer = _offer(min_quantity=5)
    link = supplier_watch.add_plan_link(plan.pk, offer.pk)
    html = body(client.get(offer_url(offer)))
    assert link_url("verify", link) not in html, "what cannot be confirmed has no button for it"
    assert "تکی نمی‌فروشد" in html
    others = next(h for h in hrefs(html) if h.startswith(offers_url(plan=plan.pk)))
    assert parse_qs(urlsplit(others).query)["plan"] == [str(plan.pk)]


def test_linking_answers_with_what_came_of_the_plan(
    client: Client, owner: User, plan: Plan
) -> None:
    """The panel asked for a confirmation after every link, whether anything differed or not."""
    supplier_feed.save_shared_usdt_rate(100_000)
    fits = _offer("fits", warranty_bucket="none", warranty_min_days=0, name="ChatGPT Plus 1M")

    def link(item: SupplierItem) -> str:
        data = {"supplier_item_id": item.pk, "plan_id": plan.pk, "offer_page": "1"}
        return body(client.post(reverse(CREATE), data, headers=FRAGMENT))

    def notice(html: str) -> tuple[str, str]:
        found = re.search(r'offer-panel__notice" data-tone="(\w+)".*?<span>(.*?)</span></p>', html)
        assert found is not None
        return found[1], unescape(found[2])

    html = link(fits)
    tone, said = notice(html)
    assert tone == "done" and "۶۸۲,۰۰۰ تومان" in said and "۳,۱۱۸,۰۰۰ تومان سود" in said
    made = PlanSupplierLink.objects.get(supplier_item=fits)
    assert link_url("verify", made) not in html
    # A shorter warranty is worth knowing and asks for nothing.
    assert '<ul class="link-card__issues" data-tone="quiet"><li>' in html
    plan.refresh_from_db()
    assert plan.cost_price == 682_000

    # A second supplier changes nothing now, and its card says who is in use.
    spare = _offer("spare", key="sup_b", price="8.0000", usd_price="8.0000", name="ChatGPT 1M b")
    html = link(spare)
    assert "این پلن را الان از \u2068Supplier sup_a\u2069 می‌خرید" in html
    assert "۳,۰۰۰,۰۰۰ تومان" in html, "the profit of this offer's own cost"

    supplier_watch.remove_plan_link(made.pk)
    supplier_watch.remove_plan_link(PlanSupplierLink.objects.get(supplier_item=spare).pk)
    waits = _needs_an_email("waits", key="sup_c", name="ChatGPT Plus 1M c")
    html = link(waits)
    assert notice(html)[0] == "attention"
    assert link_url("verify", PlanSupplierLink.objects.get(supplier_item=waits)) in html


def test_a_text_that_changed_is_only_marked_as_read(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    link = supplier_watch.add_plan_link(plan.pk, offer.pk)
    offer.description = "Shared account."
    offer.save()
    html = body(client.get(offer_url(offer), headers=FRAGMENT))
    assert "متن پیشنهاد عوض شده" in html
    seen = link_url("verify", link)
    comparison = html[html.index("link-card__compare") : html.index("</details>")]
    assert html.count(f'action="{seen}"') == comparison.count(f'action="{seen}"') == 1
    sent = {
        name: field(html, name, within=seen)
        for name in ("expected_offer_fingerprint", "expected_promise_fingerprint")
    }
    answer = body(client.post(seen, sent | {"offer_page": "1"}, headers=FRAGMENT))
    assert "متن پیشنهاد عوض شده" not in answer and f'action="{seen}"' not in answer


def test_a_profit_nobody_can_count_on_yet_is_not_shown_as_one(
    client: Client, owner: User, plan: Plan
) -> None:
    offer = _needs_an_email()
    supplier_feed.save_shared_usdt_rate(100_000)
    link = supplier_watch.add_plan_link(plan.pk, offer.pk)
    waiting = body(client.get(offer_url(offer)))
    assert "link-card__estimate" in waiting and "برآورد: <span" in waiting

    link.refresh_from_db()
    usability = supplier_watch.evaluate_link_usability(link, link.plan)
    supplier_watch.verify_plan_link(
        link.pk,
        user=owner,
        expected_offer_fingerprint=usability.current_offer_fingerprint,
        expected_promise_fingerprint=usability.current_promise_fingerprint,
    )
    confirmed = body(client.get(offer_url(offer)))
    assert "data-supplier-margin" in confirmed and "link-card__estimate" not in confirmed

    # An offer that cannot supply the plan has no profit, as on the plan's own page.
    offer.min_quantity = 5
    offer.save()
    mismatched = body(client.get(offer_url(offer)))
    assert "سود حساب نشده" in mismatched and "data-supplier-margin" not in mismatched


def test_a_row_says_the_profit_of_the_plan_in_hand_as_its_card_does(
    client: Client, owner: User, plan: Plan
) -> None:
    offer = _needs_an_email()
    supplier_feed.save_shared_usdt_rate(100_000)

    def row(which: Plan) -> str:
        html = body(client.get(offers_url(plan=which.pk, q="")))
        spot = html[html.index(f'id="offer-{offer.pk}-margin"') :]
        return spot[: spot.index("</div>")]

    # Nothing is linked yet: what the plan would earn is the reason to look at the row.
    assert "data-supplier-margin" in row(plan) and "برآورد" not in row(plan)
    supplier_watch.add_plan_link(plan.pk, offer.pk)
    assert "data-supplier-margin" in row(plan) and "برآورد" in row(plan)

    # Sold in twos and no longer one at a time: the two cannot go together.
    SupplierItem.objects.filter(pk=offer.pk).update(min_quantity=2)
    other = _make_plan(slug="one-at-a-time")
    supplier_watch.add_plan_link(other.pk, offer.pk)
    assert "سود حساب نشده" in row(other) and "data-supplier-margin" not in row(other)
    # The answer to an action renews the same spot of the row.
    answer = client.get(
        offer_url(offer, next=offers_url(plan=other.pk), plan=other.pk), headers=FRAGMENT
    )
    assert f'data-swap="offer-{offer.pk}-margin"' in body(answer)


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


def test_a_plan_in_hand_gets_its_own_name_and_length_first(client: Client, owner: User) -> None:
    plan = _make_plan(slug="plex")
    Product.objects.filter(pk=plan.product_id).update(name="Plex Pass")
    _offer("other", name="Perplexity Pro 1 Month", price="0.5000", usd_price="0.5000")
    _offer("year", name="Plex Pass 12 Months", price="1.0000", usd_price="1.0000")
    _offer("month", name="Plex Pass 1 Month", price="9.0000", usd_price="9.0000")
    guide = _offer("mention", name="Media Guide 1 Month", price="0.1000", usd_price="0.1000")
    guide.search_text += " works with plex pass"
    guide.save(update_fields=["search_text"])
    SupplierItem.objects.update(duration_days=None)
    page = client.get(offers_url(plan=plan.pk))
    assert names(page) == ["Plex Pass 1 Month", "Plex Pass 12 Months", "Media Guide 1 Month"]
    # A heading says how close the offers under it are, so no row repeats it.
    assert [
        (str(group["label"]), [offer["name"] for offer in group["offers"]])
        for group in page.context["groups"]
    ] == [
        ("هم‌نام و هم‌مدت", ["Plex Pass 1 Month"]),
        ("مدت دیگر", ["Plex Pass 12 Months"]),
        ("نام دیگر", ["Media Guide 1 Month"]),
    ]
    html = body(page)
    # The length filter has an answer of the same words.
    rows = html[html.index('id="offer-results"') :]
    assert rows.count("مدت دیگر") == 1 and rows.count("نام دیگر") == 1
    # In another order there is no such heading, and each row says it.
    by_price = client.get(offers_url(plan=plan.pk, sort="price_asc"))
    assert by_price.context["groups"] == []
    assert {
        offer["name"]: (offer["name_differs"], offer["length_differs"])
        for offer in by_price.context["offers"]
    } == {
        "Plex Pass 1 Month": (False, False),
        "Plex Pass 12 Months": (False, True),
        "Media Guide 1 Month": (True, False),
    }
    rows = body(by_price)[body(by_price).index('id="offer-results"') :]
    assert rows.count("مدت دیگر") == 1 and rows.count("نام دیگر") == 1
    # What the operator types is searched as before, parts of words included.
    typed = client.get(offers_url(plan=plan.pk, q="plex"))
    assert "Perplexity Pro 1 Month" in names(typed)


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
    assert "تأمین‌کننده این پیشنهاد را از فهرستش برداشته است" in html
    assert "برای پلن زیر پیشنهاد دیگری انتخاب کنید." in html
    assert f'action="{reverse(CREATE)}"' not in html and "data-plan-search" not in html

    refused = client.post(
        reverse(CREATE),
        {"supplier_item_id": offer.pk, "plan_id": other_plan.pk, "offer_page": "1"},
        headers=FRAGMENT,
    )
    assert 'role="alert"' in body(refused)
    assert not PlanSupplierLink.objects.filter(plan=other_plan).exists()


def test_an_offer_out_of_the_list_has_no_button_for_the_plan_in_hand(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    offer.is_active = False
    offer.save()
    html = body(client.get(offer_url(offer, plan=plan.pk), headers=FRAGMENT))
    assert f'action="{reverse(CREATE)}"' not in html
    row = html[html.index(f'data-swap="offer-{offer.pk}-action"') :]
    assert "دیگر در فهرست نیست" in row and "اتصال به پلن" not in row


def test_a_refresh_keeps_a_search_that_was_cleared_on_purpose(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    _offer("else", name="Spotify 1M")
    address = supplier_admin._with_batch_param(offers_url(plan=plan.pk, q=""), "b" * 32)
    query = parse_qs(urlsplit(address).query, keep_blank_values=True)
    assert query["q"] == [""] and query["plan"] == [str(plan.pk)]
    page = client.get(address)
    assert page.context["filters"]["q"] == "" and len(names(page)) == 2


def test_the_end_of_a_refresh_is_not_told_again_on_the_next_page(
    client: Client, owner: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supplier_offers_admin, "PAGE_SIZE", 1)
    for number in range(2):
        _offer(f"p{number}", name=f"Spotify {number + 1}M")
    page = client.get(supplier_admin._with_batch_param(offers_url(q="Spotify"), "b" * 32))
    onward = re.findall(r'href="(\?[^"]*page=2[^"]*)"', body(page))
    assert onward and all("q=Spotify" in link and "batch=" not in link for link in onward)


def test_a_save_on_a_suppliers_page_keeps_the_groups_that_were_open(
    client: Client, owner: User, offer: SupplierItem
) -> None:
    address = reverse("admin:catalog_product_supplier_detail", args=[offer.supplier.key])
    rate = {"action": "save_rate", "usdt_rate": "90000"}
    saved = client.post(f"{address}?open=grok&open=claude", rate)
    assert saved.status_code == 302
    assert parse_qs(urlsplit(saved["Location"]).query)["open"] == ["grok", "claude"]


def test_only_a_list_that_can_be_refreshed_counts_as_out_of_date(
    client: Client, owner: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supplier_feed, "is_api_configured_for", lambda key: key != "by_hand")
    old = timezone.now() - datetime.timedelta(days=9)
    _offer("a", key="by_hand", fetched_at=old)
    assert client.get(offers_url()).context["stale_count"] == 0
    _offer("b", key="sup_b", fetched_at=old)
    _offer("c", key="sup_c", last_error_code="upstream_error")
    page = client.get(offers_url())
    # The home page, the plans' page and this one give the same number.
    assert page.context["stale_count"] == supplier_watch.count_list_freshness().behind == 2
    assert "فهرست ۲ تأمین‌کننده قدیمی است" in body(page)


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
        ({"last_error_code": "upstream_error"}, "به‌روز نشد"),
        ({"fetched_at": "old"}, "۲\xa0روز پیش"),
        ({}, ""),
    ],
)
def test_an_offer_says_when_its_supplier_is_stale_or_failing(
    client: Client,
    owner: User,
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any],
    shown: str,
) -> None:
    monkeypatch.setattr(supplier_feed, "is_api_configured_for", lambda key: True)
    if state.get("fetched_at") == "old":
        state = {"fetched_at": timezone.now() - datetime.timedelta(days=2)}
    item = _offer(**state)
    SupplierSnapshot.objects.update(items_synced_at=timezone.now())
    stale = client.get(offers_url()).context["stale_count"]
    for url in (offers_url(), offer_url(item)):
        html = body(client.get(url))
        facts = html.split('class="offer__facts"', 1)[1].split("</ul>", 1)[0]
        assert (shown in facts) if shown else ("پیش" not in facts), url
        # Only a list that could not be read is a warning; an old one is a fact with its age.
        warned = re.findall(r'<li class="offer__fact--limit"[^>]*>([^<]*)</li>', html)
        assert warned == ([shown] if state.get("last_error_code") else []), url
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
    # A price in another currency waits for the rate of its own.
    other_currency = body(client.get(offer_url(roubles)))
    assert "277 RUB" in other_currency
    assert "نرخ \u2068RUB\u2069 را ثبت کنید" in other_currency
    assert "data-supplier-margin" not in other_currency
    SupplierItem.objects.filter(pk=roubles.pk).update(usd_equivalent_price=Decimal("3.5"))
    with_its_rate = body(client.get(offer_url(roubles)))
    assert "$3.50" in with_its_rate and "data-supplier-margin" in with_its_rate
    # A price of zero is a mistake in a list, and no profit is counted over it.
    SupplierItem.objects.filter(pk=dollars.pk).update(usd_equivalent_price=0, price_amount=0)
    for_nothing = body(client.get(offer_url(dollars)))
    assert "در فهرست تأمین‌کننده صفر است" in for_nothing
    assert "data-supplier-margin" not in for_nothing


def test_empty_lists_say_why_they_are_empty_and_how_to_leave(client: Client, owner: User) -> None:
    nothing = body(client.get(offers_url()))
    assert "هنوز پیشنهادی دریافت نشده است" in nothing
    SupplierSnapshot.objects.create(key="quiet", display_name="Quiet Shop")
    quiet = body(client.get(supplier_url("quiet")))
    assert "data-offer-filters" not in quiet, "there is nothing to filter yet"
    assert "این تأمین‌کننده پیشنهادی ندارد" in quiet
    # The owner cannot reach the server's settings; whoever can needs this name of it.
    assert "به مسئول سرور بدهید" in quiet and '<bdi dir="ltr">quiet</bdi>' in quiet

    plan = _make_plan()
    _offer(name="Spotify 1M")
    filtered = body(client.get(offers_url(q="nothing like this")))
    assert "پیشنهادی پیدا نکردیم" in filtered and "پاک کردن جستجو و فیلترها" in filtered
    assert offers_url() in hrefs(filtered)
    for_plan = body(client.get(offers_url(plan=plan.pk)))
    assert "پیشنهادی برای این پلن پیدا نکردیم" in for_plan
    assert offers_url(plan=plan.pk, q="") in hrefs(for_plan)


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
    before = PlanSupplierLink.objects.get(pk=link.pk).verified_at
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
    assert (link.verified_at, link.verified_by_id) == (before, None)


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


# ------------------------------------------------------------------------ how it is built


def test_the_list_reads_the_rate_once_and_costs_the_same_for_more_offers(
    client: Client, owner: User, plan: Plan
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    linked = _offer("first", name="ChatGPT Plus 1M first")
    supplier_watch.add_plan_link(plan.pk, linked.pk)
    client.get(offers_url())
    for url in (offers_url(), offers_url(q="chatgpt"), offers_url(plan=plan.pk), supplier_url()):
        few = _queries(client, url)
        rate_reads = [query for query in few if 'FROM "catalog_suppliersettings"' in query]
        assert len(rate_reads) == 1, (url, rate_reads)
        for number in range(6):
            _offer(f"more-{url[-5:]}-{number}", name=f"ChatGPT Plus 1M more {number}")
        # The first request after a supplier's list changed writes down that it was read.
        client.get(url)
        many = _queries(client, url)
        assert len(many) <= len(few), url
        assert len(many) <= 26, (url, len(many))
    # Nothing keeps the old rate for the next request.
    assert "682,000" in _latin(client.get(offers_url(q="first")), linked)
    supplier_feed.save_shared_usdt_rate(200_000)
    assert "1,364,000" in _latin(client.get(offers_url(q="first")), linked)


def test_a_plan_in_hand_never_loads_its_suppliers_whole_lists(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    supplier_watch.add_plan_link(plan.pk, offer.pk)
    for url in (offers_url(plan=plan.pk), offer_url(offer, plan=plan.pk)):
        client.get(url)
        heavy = [
            sql
            for sql in _queries(client, url)
            if '"catalog_suppliersnapshot"."items"' in sql
            or '"catalog_suppliersnapshot"."avatar_data"' in sql
        ]
        assert heavy == [], url


def _queries(client: Client, url: str) -> list[str]:
    with CaptureQueriesContext(connection) as asked:
        client.get(url)
        return [query["sql"] for query in asked]


def _latin(response: Any, item: SupplierItem) -> str:
    (offer,) = [offer for offer in response.context["offers"] if offer["id"] == item.pk]
    return str(offer["estimated_toman_display"]).translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٬", "0123456789,")
    )


def test_no_heading_skips_a_level(
    client: Client, owner: User, plan: Plan, offer: SupplierItem
) -> None:
    supplier_watch.add_plan_link(plan.pk, offer.pk)
    _offer("else", name="Spotify 1M", section_key="spotify")
    pages = {
        "list": offers_url(),
        "found": offers_url(q="spotify"),
        "plan": offers_url(plan=plan.pk),
        "supplier": supplier_url(),
        "offer": offer_url(offer),
        "changes": reverse("admin:catalog_product_supplier_changes"),
        "suppliers": reverse("admin:catalog_product_supplier"),
    }
    for name, url in pages.items():
        # The menu and the search over the page are the shell's own.
        page = body(client.get(url)).split("<h1", 1)[1].split("command-results", 1)[0]
        levels = [1, *(int(level) for level in re.findall(r"<h([1-6])[\s>]", page))]
        steps = [(a, b) for a, b in pairwise(levels) if b > a + 1]
        assert not steps, (name, levels)


# --------------------------------------------------------------------------- the words


@pytest.mark.parametrize(
    ("days", "written", "shown"),
    [
        (90, "3 months", "۳ ماه"),
        (None, "7d", "۷ روز"),
        (None, "14 Days", "۱۴ روز"),
        (None, "1 month", "۱ ماه"),
        (None, "12M", "۱۲ ماه"),
        (None, "2 years", "۲ سال"),
        (None, "Lifetime", "بدون پایان"),
        (None, "perpetual", "بدون پایان"),
        (None, "Not specified", ""),
        (None, "", ""),
        # What is not one plain length stays the supplier's own words.
        (None, "6-7 days", "6-7 days"),
        (None, "until used", "until used"),
    ],
)
def test_a_length_without_a_number_is_read_from_the_suppliers_own_words(
    days: int | None, written: str, shown: str
) -> None:
    assert supplier_feed._format_duration_human(days, written) == shown


@pytest.mark.parametrize(
    ("days", "shown"),
    [(1, "1 day"), (20, "20 days"), (30, "1 month"), (90, "3 months"), (730, "2 years")],
)
def test_the_english_panel_counts_the_unit_of_a_length(days: int, shown: str) -> None:
    with translation.override("en"):
        assert supplier_feed._format_duration_human(days, "") == shown


def test_two_codes_of_one_delivery_type_are_one_choice() -> None:
    assert supplier_feed.product_type_label("") == ""
    assert supplier_feed.product_type_label("zz_new_code") == "سایر"
    for code, label in supplier_feed.PRODUCT_TYPE_LABELS.items():
        same = supplier_feed.product_types_named_like(code)
        assert code in same
        assert {supplier_feed.product_type_label(other) for other in same} == {str(label)}


def test_whole_words_are_not_pieces_of_other_words() -> None:
    supplier = SupplierSnapshot.objects.create(key="shop", currency="USD")
    for number, name in enumerate(("Plex Pass 1M", "Perplexity Pro", "[Plex] key", "کلید پلکس")):
        SupplierItem.objects.create(
            supplier=supplier,
            product_id=str(number),
            name=name,
            search_text=name.lower(),
            price_amount=Decimal("1"),
            price_currency="USD",
        )

    def found(text: str) -> set[str]:
        return set(
            SupplierItem.objects.filter(supplier_feed.whole_words_q(text)).values_list(
                "name", flat=True
            )
        )

    assert found("plex") == {"Plex Pass 1M", "[Plex] key"}
    assert found("Pass Plex") == {"Plex Pass 1M"}
    assert found("پلکس") == {"کلید پلکس"}
    assert found("c++ (plex)") == set()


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
