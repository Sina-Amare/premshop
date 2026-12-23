"""One state for a link and one answer about a supplier's list, the same on every page."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog import supplier_admin, supplier_feed, supplier_offers_admin, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    Product,
    SupplierItem,
    SupplierRefreshJob,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.catalog.supplier_watch_admin import build_plan_sourcing_panel, summarize_plan_links_light
from apps.catalog.tests.test_supplier_watch import _make_plan, _make_supplier_and_item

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


def _confirmed(owner: User, **offer: Any) -> PlanSupplierLink:
    supplier_feed.save_shared_usdt_rate(100_000)
    _supplier, item = _make_supplier_and_item(**offer)
    link = supplier_watch.add_plan_link(_make_plan().pk, item.pk)
    supplier_watch.verify_plan_link(link.pk, user=owner)
    return PlanSupplierLink.objects.get(pk=link.pk)


def _offer(link: PlanSupplierLink, **values: Any) -> None:
    SupplierItem.objects.filter(pk=link.supplier_item_id).update(**values)


def _list_from(link: PlanSupplierLink, **age: float) -> None:
    SupplierSnapshot.objects.filter(pk=link.supplier_item.supplier_id).update(
        fetched_at=timezone.now() - timedelta(**age)
    )


def _unverify(link: PlanSupplierLink) -> None:
    PlanSupplierLink.objects.filter(pk=link.pk).update(verified_at=None)


def _mismatch(link: PlanSupplierLink) -> None:
    Product.objects.filter(pk=link.plan.product_id).update(
        delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT
    )


def _mismatch_unverified(link: PlanSupplierLink) -> None:
    _unverify(link)
    _mismatch(link)


def _unverified_on_an_old_list(link: PlanSupplierLink) -> None:
    _unverify(link)
    _list_from(link, hours=9)


def _unverified_out_of_stock(link: PlanSupplierLink) -> None:
    _unverify(link)
    _offer(link, stock_status="out_of_stock", available=0)


STATES: list[tuple[Callable[[PlanSupplierLink], None], str, str, str]] = [
    (lambda link: None, "ready", "آماده", "done"),
    # The price approval's own limit is stricter, and says so there; the state does not move.
    (lambda link: _list_from(link, hours=2), "ready", "آماده", "done"),
    (lambda link: _list_from(link, hours=7), "old_list", "فهرست قدیمی", "attention"),
    (_unverify, "unverified", "در انتظار تأیید", "attention"),
    (_unverified_on_an_old_list, "unverified", "در انتظار تأیید", "attention"),
    (_unverified_out_of_stock, "unverified", "در انتظار تأیید", "attention"),
    (
        lambda link: _offer(link, description="Shared account."),
        "drifted",
        "نیاز به تأیید دوباره",
        "attention",
    ),
    (_mismatch, "mismatch", "با پلن هم‌خوان نیست", "problem"),
    (_mismatch_unverified, "mismatch", "با پلن هم‌خوان نیست", "problem"),
    (lambda link: _offer(link, is_active=False), "removed", "حذف‌شده از تأمین‌کننده", "problem"),
    (
        lambda link: _offer(link, stock_status="out_of_stock", available=0),
        "blocked",
        "ناموجود",
        "problem",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize(("change", "key", "label", "tone"), STATES)
def test_every_page_names_a_link_with_the_same_word(
    panel: Client,
    owner: User,
    change: Callable[[PlanSupplierLink], None],
    key: str,
    label: str,
    tone: str,
) -> None:
    link = _confirmed(owner)
    change(link)
    link = PlanSupplierLink.objects.select_related("supplier_item__supplier", "plan__product").get(
        pk=link.pk
    )
    state = supplier_watch.link_state(supplier_watch.evaluate_link_usability(link, link.plan))
    assert (state.key, str(state.label), state.tone) == (key, label, tone)

    said = {}
    listed = summarize_plan_links_light(link.plan, [link])
    said["the lists and the product guide"] = (listed["status_label"], listed["status_tone"])
    form = build_plan_sourcing_panel(
        link.plan, [link], settings_row=supplier_watch.get_watch_settings()
    )
    said["the product form"] = (form["links"][0]["status_label"], form["links"][0]["status_tone"])
    (offer,) = supplier_offers_admin.links_by_offer([link.supplier_item_id])[link.supplier_item_id]
    said["the offers list"] = (offer["state_label"], offer["tone"])
    page = panel.get(reverse("admin:catalog_product_supplier_watch_plan", args=[link.plan_id]))
    (card,) = page.context["link_cards"]
    said["the plan page, supplier"] = (str(card["state_label"]), card["state_tone"])
    said["the plan page, heading"] = (
        str(page.context["supply_label"]),
        page.context["supply_tone"],
    )
    (row,) = panel.get(WATCH, {"filter": "all"}).context["plan_rows"]
    said["the plans' supply list"] = (row["state_label"], row["state_tone"])
    assert said == dict.fromkeys(said, (label, tone))


@pytest.mark.django_db
def test_a_ready_backup_is_the_state_of_the_plan_and_not_of_its_main_link(owner: User) -> None:
    link = _confirmed(owner)
    _other, spare = _make_supplier_and_item(key="spare", product_id="spare")
    backup = supplier_watch.add_plan_link(link.plan_id, spare.pk)
    supplier_watch.verify_plan_link(backup.pk, user=owner)
    _offer(link, stock_status="out_of_stock", available=0)
    links = list(
        PlanSupplierLink.objects.select_related("supplier_item__supplier").order_by("priority")
    )
    supply = supplier_watch.evaluate_plan_supply(Plan.objects.get(pk=link.plan_id), links)
    assert supplier_watch.plan_state(supply).key == "backup_ready"
    assert supplier_watch.link_state(supply.link_evals[0]).key == "blocked"
    assert supplier_watch.plan_state(
        supplier_watch.evaluate_plan_supply(link.plan, [])
    ) == supplier_watch.LinkState("none", "بدون تأمین‌کننده", "attention")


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


@pytest.mark.django_db
def test_the_price_approval_keeps_its_own_stricter_limit(panel: Client, owner: User) -> None:
    link = _confirmed(owner)
    _list_from(link, minutes=46)
    settings_row = supplier_watch.get_watch_settings()
    token = supplier_watch.build_approval_token(link.plan, link, usdt_rate_toman=100_000)
    with pytest.raises(supplier_watch.WatchServiceError, match="۴۵"):
        supplier_watch.apply_supplier_price_approval(
            token=token,
            new_cost_price=Decimal(682_000),
            new_sale_price=Decimal(3_900_000),
            user=owner,
        )
    assert settings_row.watch_interval_minutes == 15

    url = reverse("admin:catalog_product_supplier_watch_plan", args=[link.plan_id])
    page = panel.get(url)
    # Every page calls this list up to date, so this one says why no price can be saved yet.
    assert str(page.context["supply_label"]) == "آماده"
    assert page.context["margin_display"]
    assert not page.context["approval_token"]
    text = page.content.decode()
    assert "فهرست تأمین‌کننده باید کمتر از ۴۵ دقیقه پیش گرفته شده باشد" in text
    # One button for it, beside the sentence that asks for it.
    refresh = reverse(
        "admin:catalog_product_supplier_refresh_one",
        kwargs={"supplier_key": link.supplier_item.supplier.key},
    )
    assert text.count(f'action="{refresh}"') == 1

    SupplierRefreshJob.objects.create(
        supplier=link.supplier_item.supplier,
        token=f"asked-{link.pk}",
        status=SupplierRefreshJob.Status.QUEUED,
    )
    waiting = panel.get(url).content.decode()
    # Asked for: the button gives way to where it stands, so it is not pressed twice.
    assert f'action="{refresh}"' not in waiting
    assert str(supplier_admin.JOB_STATUS_LABELS[SupplierRefreshJob.Status.QUEUED]) in waiting

    _list_from(link, minutes=1)
    assert panel.get(url).context["approval_token"]


@pytest.mark.django_db
def test_a_backups_price_form_says_why_it_is_not_the_main_suppliers(
    panel: Client, owner: User
) -> None:
    """Over a working form stood that a price needs a list younger than 45 minutes."""
    link = _confirmed(owner)
    _list_from(link, minutes=60)
    spares = []
    for key in ("sup_b", "sup_c"):
        _supplier, item = _make_supplier_and_item(key=key, product_id=key)
        spare = supplier_watch.add_plan_link(link.plan_id, item.pk)
        supplier_watch.verify_plan_link(spare.pk, user=owner)
        spares.append(PlanSupplierLink.objects.get(pk=spare.pk))
    url = reverse("admin:catalog_product_supplier_watch_plan", args=[link.plan_id])

    page = panel.get(url)
    assert page.context["chosen_eval"].link == spares[0]
    text = page.content.decode()
    assert "فهرست تأمین‌کننده‌ی اصلی بیش از ۴۵ دقیقه پیش گرفته شده است" in text
    assert "برای ثبت قیمت، فهرست تأمین‌کننده باید" not in text
    # The way to the main supplier's price stays beside the sentence.
    refresh = reverse(
        "admin:catalog_product_supplier_refresh_one", kwargs={"supplier_key": "sup_a"}
    )
    assert text.count(f'action="{refresh}"') == 1
    assert text.index(f'action="{refresh}"') > text.index('id="watch-approval-heading"')

    # The main one is out of stock: a backup with an older list is no reason for anything.
    _offer(link, stock_status="out_of_stock", available=0)
    _list_from(link, minutes=1)
    _list_from(spares[0], minutes=60)
    page = panel.get(url)
    assert page.context["chosen_eval"].link == spares[1]
    assert page.context["price_wait"] is None

    # Without a rate there is no form, so nothing speaks of the price under it.
    _list_from(link, minutes=60)
    _offer(link, stock_status="in_stock", available=10)
    SupplierSettings.objects.update(usdt_rate_toman=None)
    text = panel.get(url).content.decode()
    assert (
        "برای ثبت قیمت، فهرست تأمین‌کننده باید" in text and "تأمین‌کننده‌ی جایگزین است" not in text
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("change", "basis"),
    [
        (lambda link: None, "counted"),
        (_unverify, "estimate"),
        (_unverified_on_an_old_list, "estimate"),
        (lambda link: _offer(link, description="Shared account."), "estimate"),
        (lambda link: _list_from(link, hours=7), "estimate"),
        (_unverified_out_of_stock, "none"),
        (_mismatch, "none"),
        (lambda link: _offer(link, is_active=False), "none"),
        (lambda link: _offer(link, stock_status="out_of_stock", available=0), "none"),
        (
            lambda link: _offer(
                link, stock_status="out_of_stock", available=0, stock_inferred_oos=True
            ),
            "none",
        ),
        (lambda link: _offer(link, stock_status="unknown", available=None), "none"),
        (lambda link: _offer(link, stock_status="manual", available=None), "none"),
    ],
)
def test_every_page_gives_a_link_the_same_profit(
    panel: Client, owner: User, change: Callable[[PlanSupplierLink], None], basis: str
) -> None:
    """The plan's page counted nothing for an offer that went out of stock, while the offer's own
    page and its row still called it a profit."""
    link = _confirmed(owner)
    change(link)
    plan_page = panel.get(
        reverse("admin:catalog_product_supplier_watch_plan", args=[link.plan_id])
    ).context
    offer_page = panel.get(
        reverse("admin:catalog_product_supplier_offer", args=[link.supplier_item_id])
    )
    (card,) = offer_page.context["cards"]
    listed = panel.get(
        reverse("admin:catalog_product_supplier_offers"), {"plan": link.plan_id, "q": ""}
    )
    # An offer that left its supplier's list has no row.
    rows = [("the offers list", row) for row in listed.context["offers"]]

    # The plan's page keeps the figure of an old list for the note.
    is_estimate = plan_page["margin_is_estimate"] or "برآورد" in plan_page["margin_note"]
    said = {
        "the plan page": (
            "estimate" if is_estimate else "counted" if plan_page["margin_display"] else "none"
        ),
        **{
            place: (
                "none"
                if shown.get("has_no_profit")
                else "estimate" if shown["margin_is_estimate"] else "counted"
            )
            for place, shown in (("the offer page", card), *rows)
        },
    }
    assert said == dict.fromkeys(said, basis)
    for response in (offer_page, listed):
        assert ("data-supplier-margin" in response.content.decode()) is (basis != "none")
