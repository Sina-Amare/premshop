"""One state for a link and one answer about a supplier's list, the same on every page."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog import supplier_feed, supplier_offers_admin, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    SupplierItem,
    SupplierSnapshot,
)
from apps.catalog.supplier_watch_admin import build_plan_sourcing_panel, summarize_plan_links_light
from apps.catalog.tests.test_supplier_watch import _make_plan, _make_supplier_and_item
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.conftest import encryption_keys as encryption_keys

HOME = reverse("admin:index")
WATCH = reverse("admin:catalog_product_supplier_watch")


@pytest.fixture
def owner(db: Any) -> User:
    return User.objects.create_superuser(phone="+989120000001")


@pytest.fixture
def panel(client: Client, owner: User) -> Client:
    client.force_login(owner)
    return client


@pytest.fixture(autouse=True)
def _a_key_for_every_supplier(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a supplier with a key has a list that can be refreshed, and so grow old."""
    monkeypatch.setattr(supplier_feed, "is_api_configured_for", lambda key: key != "by_hand")


def _linked(**offer: Any) -> PlanSupplierLink:
    supplier_feed.save_shared_usdt_rate(100_000)
    _supplier, item = _make_supplier_and_item(**offer)
    link = supplier_watch.add_plan_link(_make_plan().pk, item.pk)
    return PlanSupplierLink.objects.get(pk=link.pk)


def _offer(link: PlanSupplierLink, **values: Any) -> None:
    SupplierItem.objects.filter(pk=link.supplier_item_id).update(**values)


def _list_from(link: PlanSupplierLink, **age: float) -> None:
    SupplierSnapshot.objects.filter(pk=link.supplier_item.supplier_id).update(
        fetched_at=timezone.now() - timedelta(**age)
    )


def _silent(link: PlanSupplierLink) -> None:
    _list_from(link, hours=7)
    SupplierSnapshot.objects.filter(pk=link.supplier_item.supplier_id).update(
        last_error_code="timeout"
    )


def _differs(link: PlanSupplierLink) -> None:
    _offer(link, purchase_requirements={"customer_email": True})


def _differs_on_an_old_list(link: PlanSupplierLink) -> None:
    _differs(link)
    _list_from(link, hours=9)


def _differs_and_is_out(link: PlanSupplierLink) -> None:
    _differs(link)
    _offer(link, **OUT)


def _misfits_and_differs(link: PlanSupplierLink) -> None:
    _differs(link)
    _offer(link, min_quantity=5)


OUT: dict[str, Any] = {"stock_status": "out_of_stock", "available": 0}
NOBODY = ("هیچ تأمین‌کننده‌ای موجود ندارد", "problem")
# What happens to the only offer of a plan, what its link then says, and the plan where that is
# another word, and what the profit beside the link is worth.
CASES: list[
    tuple[Callable[[PlanSupplierLink], None], str, tuple[str, str], tuple[str, str] | None, str]
] = [
    (lambda link: None, "ready", ("آماده", "done"), None, "counted"),
    (lambda link: _list_from(link, hours=2), "ready", ("آماده", "done"), None, "counted"),
    # Old because nobody asked for it, and old because the supplier does not answer.
    (lambda link: _list_from(link, hours=7), "ready", ("آماده", "done"), None, "counted"),
    (_silent, "silent", ("فهرست قدیمی", "attention"), None, "counted"),
    (_differs, "unverified", ("در انتظار تأیید", "attention"), None, "estimate"),
    (_differs_on_an_old_list, "unverified", ("در انتظار تأیید", "attention"), None, "estimate"),
    (_differs_and_is_out, "unverified", ("در انتظار تأیید", "attention"), None, "estimate"),
    (
        lambda link: _offer(link, description="Shared account."),
        "drifted",
        ("متن پیشنهاد عوض شده", "attention"),
        None,
        "counted",
    ),
    (
        lambda link: _offer(link, min_quantity=5),
        "mismatch",
        ("با پلن هم‌خوان نیست", "problem"),
        None,
        "none",
    ),
    (_misfits_and_differs, "mismatch", ("با پلن هم‌خوان نیست", "problem"), None, "none"),
    (
        lambda link: _offer(link, is_active=False),
        "removed",
        ("حذف‌شده از تأمین‌کننده", "problem"),
        NOBODY,
        "counted",
    ),
    (lambda link: _offer(link, **OUT), "blocked", ("ناموجود", "problem"), NOBODY, "counted"),
    (
        lambda link: _offer(link, **OUT, stock_inferred_oos=True),
        "blocked",
        ("احتمالاً ناموجود", "problem"),
        NOBODY,
        "counted",
    ),
    (
        lambda link: _offer(link, stock_status="unknown", available=None),
        "blocked",
        ("موجودی نامشخص", "attention"),
        None,
        "counted",
    ),
]


def _pages(panel: Client, plan_id: int) -> dict[str, Any]:
    """Every page that names the links of a plan or the state of its supply."""
    offers = reverse("admin:catalog_product_supplier_offers")
    items = PlanSupplierLink.objects.filter(plan=plan_id).order_by("priority")
    return {
        "plan": panel.get(reverse("admin:catalog_product_supplier_watch_plan", args=[plan_id])),
        "listed": panel.get(offers, {"plan": plan_id, "q": ""}),
        "offers": [
            panel.get(reverse("admin:catalog_product_supplier_offer", args=[item]))
            for item in items.values_list("supplier_item_id", flat=True)
        ],
    }


def _words_of_the_plan(panel: Client, plan: Plan, pages: dict[str, Any]) -> dict[str, Any]:
    links = list(supplier_watch.plan_links([plan.pk]))
    listed = summarize_plan_links_light(plan, links)
    form = build_plan_sourcing_panel(plan, links, settings_row=supplier_watch.get_watch_settings())
    (row,) = panel.get(WATCH, {"filter": "all"}).context["plan_rows"]
    page = pages["plan"].context
    return {
        "the lists": (listed["status_label"], listed["status_tone"]),
        "the product form": (form["supply_label"], form["supply_tone"]),
        "the plan page": (str(page["supply_label"]), page["supply_tone"]),
        "the plans' supply list": (row["state_label"], row["state_tone"]),
    }


@pytest.mark.django_db
@pytest.mark.parametrize(("change", "key", "word", "plan_word", "basis"), CASES)
def test_every_page_names_a_link_and_its_profit_the_same(
    panel: Client,
    change: Callable[[PlanSupplierLink], None],
    key: str,
    word: tuple[str, str],
    plan_word: tuple[str, str] | None,
    basis: str,
) -> None:
    link = _linked()
    change(link)
    (link,) = supplier_watch.plan_links([link.plan_id])
    plan = Plan.objects.select_related("product", "watch_state").get(pk=link.plan_id)
    assert supplier_watch.link_state(supplier_watch.evaluate_link_usability(link, plan)).key == key

    pages = _pages(panel, plan.pk)
    form = build_plan_sourcing_panel(plan, [link], settings_row=supplier_watch.get_watch_settings())
    (card,) = pages["offers"][0].context["cards"]
    (plan_card,) = pages["plan"].context["link_cards"]
    found = supplier_offers_admin.links_by_offer([link.supplier_item_id], rate=100_000)
    (offer,) = found[link.supplier_item_id]
    said = {
        "the product form": (form["links"][0]["status_label"], form["links"][0]["status_tone"]),
        "the offers list": (offer["state_label"], offer["tone"]),
        "the offer page": (str(card["state_label"]), card["tone"]),
        "the plan page": (str(plan_card["state_label"]), plan_card["state_tone"]),
    }
    assert said == dict.fromkeys(said, word)
    said = _words_of_the_plan(panel, plan, pages)
    assert said == dict.fromkeys(said, plan_word or word)

    # An offer that left its supplier's list has no row.
    rows = pages["listed"].context["offers"]
    shown = {"the offer page": card} | ({"the offers list": rows[0]} if rows else {})
    worth = {
        place: (
            "none"
            if one.get("has_no_profit")
            else "estimate" if one["margin_is_estimate"] else "counted"
        )
        for place, one in shown.items()
    }
    assert worth == dict.fromkeys(worth, basis)
    if basis != "none":
        assert {one["margin"] for one in shown.values()} == {3_800_000 - 682_000}
    if basis == "counted":
        assert pages["plan"].context["margin_display"] == "۳,۱۱۸,۰۰۰ تومان"
    for response in [pages["offers"][0], *([pages["listed"]] if rows else [])]:
        assert ("data-supplier-margin" in response.content.decode()) is (basis != "none")


# The plan is sold for 1,500,000 and the rate is 100,000: a dollar price is its cost and its profit.
SCENES: list[tuple[str, dict[str, Any], dict[str, Any], tuple[str, str], list[str]]] = [
    (
        "its main supplier",
        {"usd_price": "10"},
        {"usd_price": "12"},
        ("آماده", "done"),
        ["", "پلن الان از \u2068Supplier main\u2069 تأمین می‌شود"],
    ),
    (
        "a backup",
        {"usd_price": "10", **OUT},
        {"usd_price": "12"},
        ("از جایگزین", "attention"),
        [
            "پلن الان از \u2068Supplier spare\u2069 تأمین می‌شود",
            "پلن الان از همین پیشنهاد تأمین می‌شود",
        ],
    ),
    (
        "nobody, for loss",
        {"usd_price": "16"},
        {"usd_price": "17"},
        ("فروش متوقف، قیمت تأمین بیشتر است", "problem"),
        ["فروش متوقف، قیمت تأمین بیشتر است"] * 2,
    ),
    (
        "nobody has it",
        {"usd_price": "10", **OUT},
        {"usd_price": "12", **OUT},
        NOBODY,
        [NOBODY[0]] * 2,
    ),
    (
        "undecided",
        {"usd_price": "10", "stock_status": "unknown", "available": None},
        {"usd_price": "12", **OUT},
        ("موجودی نامشخص", "attention"),
        ["", ""],
    ),
    (
        "waiting",
        {"usd_price": "10", "purchase_requirements": {"customer_email": True}},
        {"usd_price": "12", "purchase_requirements": {"customer_email": True}},
        ("در انتظار تأیید", "attention"),
        ["", ""],
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("main", "spare", "word", "sources"),
    [scene[1:] for scene in SCENES],
    ids=[scene[0] for scene in SCENES],
)
def test_a_plan_of_two_suppliers_is_the_same_on_every_page(
    panel: Client,
    main: dict[str, Any],
    spare: dict[str, Any],
    word: tuple[str, str],
    sources: list[str],
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(sale_price=1_500_000)
    for key, values in (("main", main), ("spare", spare)):
        _supplier, item = _make_supplier_and_item(key=key, product_id=key, **values)
        supplier_watch.add_plan_link(plan.pk, item.pk)
    plan = Plan.objects.select_related("product", "watch_state").get(pk=plan.pk)
    pages = _pages(panel, plan.pk)
    said = _words_of_the_plan(panel, plan, pages)
    assert said == dict.fromkeys(said, word)
    cards = [page.context["cards"][0] for page in pages["offers"]]
    # Each offer says where the plan is sold from, and the profit of its own cost.
    assert [card["source"] for card in cards] == sources
    costs = [int(values["usd_price"]) * 100_000 for values in (main, spare)]
    assert [card["margin"] for card in cards] == [1_500_000 - cost for cost in costs]
    rows = {row["id"]: row["margin"] for row in pages["listed"].context["offers"]}
    assert sorted(rows.values()) == sorted(card["margin"] for card in cards)
    # The plan's own cost and profit are those of the supplier it says it is sold from.
    if word[1] != "problem" and word[0] != "در انتظار تأیید":
        used = 1 if word[0] == "از جایگزین" else 0
        assert pages["plan"].context["margin"].margin_toman == cards[used]["margin"]


@pytest.mark.django_db
def test_stock_that_open_orders_need_is_not_free_on_any_page(panel: Client) -> None:
    link = _linked(available=2)
    Plan.objects.filter(pk=link.plan_id).update(max_quantity=2)
    buyer = User.objects.create_user("buyer@example.test")
    place_order(user=buyer, lines=[OrderLine(link.plan, 2, None)])
    pages = _pages(panel, link.plan_id)
    found = supplier_offers_admin.links_by_offer([link.supplier_item_id], rate=100_000)
    (offer,) = found[link.supplier_item_id]
    said = {
        offer["state_label"],
        str(pages["offers"][0].context["cards"][0]["state_label"]),
        str(pages["plan"].context["link_cards"][0]["state_label"]),
    }
    assert said == {"همه سفارش داده شده"}


@pytest.mark.django_db
def test_a_plan_without_a_supplier_says_so_everywhere(panel: Client) -> None:
    plan = _make_plan()
    listed = summarize_plan_links_light(plan, [])
    page = panel.get(reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])).context
    assert (listed["status_label"], listed["status_tone"]) == ("بدون تأمین‌کننده", "attention")
    assert (str(page["supply_label"]), page["supply_tone"]) == ("بدون تأمین‌کننده", "attention")


# One answer about the age of a list


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("ages", "failed", "behind", "tab"),
    [
        ({"a": 1, "b": 5.5}, (), 0, ""),
        ({"a": 1, "b": 7}, (), 1, "?status=stale"),
        ({"a": 1, "b": 1}, ("b",), 1, "?status=attention"),
        ({"a": 1, "b": None}, (), 1, "?status=attention"),
        # Both kinds: no tab holds them all, so the whole page opens.
        ({"a": 7, "b": 1}, ("b",), 2, ""),
    ],
)
def test_home_offers_and_suppliers_count_the_same_lists(
    panel: Client, ages: dict[str, float | None], failed: tuple[str, ...], behind: int, tab: str
) -> None:
    now = timezone.now()
    for key, hours in ages.items():
        _make_supplier_and_item(
            key=key,
            product_id=key,
            fetched_at=None if hours is None else now - timedelta(hours=hours),
            last_error_code="timeout" if key in failed else "",
        )
    # Entered by hand: it has no list, so it is never «not up to date».
    _make_supplier_and_item(key="by_hand", product_id="by_hand", fetched_at=None)

    lists = supplier_watch.count_list_freshness()
    suppliers = reverse("admin:catalog_product_supplier")
    assert (lists.total, lists.behind, lists.url) == (2, behind, f"{suppliers}{tab}")

    offers = panel.get(reverse("admin:catalog_product_supplier_offers")).context
    assert offers["stale_count"] == behind
    home = panel.get(HOME).context
    jobs = {job.key: job for job in home["work"]["jobs"]}
    unread = list(ages.values()).count(None)
    # A list that never came is a step of the setup; any other one behind is a line of work.
    assert [step.key for step in home["setup_steps"]] == ["suppliers"] * unread
    if behind > unread:
        assert (jobs["lists"].count, jobs["lists"].url) == (behind, lists.url)
    else:
        assert "lists" not in jobs
    if tab:
        assert panel.get(lists.url).context["shown_count"] == behind
