"""The supplier directory, the offer changes, the plans' supply list and one plan's review."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Browser, Page, expect

from apps.accounts.models import User
from apps.catalog import supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    Product,
    SupplierAlert,
    SupplierItem,
    SupplierItemChange,
    SupplierSnapshot,
)
from apps.catalog.tests.test_admin_browser import browser_cookies
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_supplier_watch import _make_plan, _make_supplier_and_item

DIRECTORY = reverse("admin:catalog_product_supplier")
CHANGES = reverse("admin:catalog_product_supplier_changes")
WATCH = reverse("admin:catalog_product_supplier_watch")
OFFERS = reverse("admin:catalog_product_supplier_offers")


def _plan_url(plan: Plan) -> str:
    return reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk})


def _named_plan(
    name: str, *, slug: str, status: str = Product.Status.ACTIVE, **prices: Any
) -> Plan:
    plan = _make_plan(slug=slug, status=status, **prices)
    plan.product.name = name
    plan.product.save()
    return plan


def _linked_plan(idx: int, owner: User, *, verified: bool = True) -> PlanSupplierLink:
    plan = _make_plan(slug=f"linked-{idx}")
    _, item = _make_supplier_and_item(key=f"linked_{idx}", product_id=f"linked-offer-{idx}")
    link = supplier_watch.add_plan_link(plan.pk, item.pk)
    if verified:
        supplier_watch.verify_plan_link(link.pk, user=owner)
    return link


def _change(supplier: SupplierSnapshot, product_id: str, **values: Any) -> SupplierItemChange:
    defaults: dict[str, Any] = {
        "item_name": f"Offer {product_id}",
        "section_key": "chatgpt",
        "kind": SupplierItemChange.Kind.PRICE_DROP,
        "old_price_amount": Decimal("8.0000"),
        "new_price_amount": Decimal("6.0000"),
        "old_currency": "USD",
        "new_currency": "USD",
        "detected_at": timezone.now(),
    }
    return SupplierItemChange.objects.create(
        supplier=supplier, product_id=product_id, **(defaults | values)
    )


@pytest.fixture
def owner(db: Any) -> User:
    return User.objects.create_superuser(phone="+989120000001")


@pytest.fixture
def panel(client: Client, owner: User) -> Client:
    client.force_login(owner)
    return client


def _queries(client: Client, url: str) -> int:
    client.get(url)
    with CaptureQueriesContext(connection) as captured:
        assert client.get(url).status_code == 200
    return len(captured)


@pytest.mark.django_db
def test_the_supply_pages_open_only_for_the_owner_and_are_never_cached(
    client: Client, owner: User
) -> None:
    pages = [DIRECTORY, CHANGES, WATCH, _plan_url(_make_plan())]
    staff = User.objects.create_user(phone="+989120000002", is_staff=True)
    staff.user_permissions.set(Permission.objects.filter(content_type__app_label="catalog"))
    for page in pages:
        assert client.get(page).status_code == 302, page
    client.force_login(staff)
    for page in pages:
        assert client.get(page).status_code == 403, page
    client.force_login(owner)
    for page in pages:
        answer = client.get(page)
        assert answer.status_code == 200, page
        assert "no-store" in answer["Cache-Control"] and "private" in answer["Cache-Control"], page


# The plans list


@pytest.mark.django_db
def test_plans_of_drafts_can_be_given_a_supplier_too(panel: Client, owner: User) -> None:
    """The old select left the drafts out as soon as one product was published."""
    draft = _named_plan("Alpha Draft", slug="alpha-draft", status=Product.Status.DRAFT)
    published = _named_plan("Zeta Live", slug="zeta-live")
    linked = _linked_plan(1, owner).plan

    page = panel.get(WATCH, {"filter": "missing"})
    groups = page.context["unsupplied_groups"]
    # What customers can already buy comes before what is still being written.
    assert [group["product"].name for group in groups] == ["Zeta Live", "Alpha Draft"]
    assert page.context["missing_count"] == 2
    listed = {entry["plan"].pk: entry["offers_url"] for g in groups for entry in g["plans"]}
    assert linked.pk not in listed
    for plan in (draft, published):
        assert listed[plan.pk] == f"{OFFERS}?plan={plan.pk}"
        assert f'href="{OFFERS}?plan={plan.pk}"' in page.content.decode()
    assert "پیدا کردن پیشنهاد" in page.content.decode()
    # A plan is chosen from the list, not from a select with every plan and every offer.
    assert 'name="plan_id"' not in page.content.decode()

    only_drafts = panel.get(WATCH, {"filter": "missing", "status": "draft"})
    assert [g["product"].name for g in only_drafts.context["unsupplied_groups"]] == ["Alpha Draft"]


@pytest.mark.django_db
def test_the_plans_page_opens_on_the_list_that_has_something_to_do(
    panel: Client, owner: User
) -> None:
    empty = panel.get(WATCH)
    assert empty.context["tab_key"] == "all"
    assert "هنوز هیچ پلنی به پیشنهاد تأمین‌کننده وصل نیست" in empty.content.decode()
    _make_plan(slug="waiting")
    assert panel.get(WATCH).context["tab_key"] == "missing"
    _linked_plan(1, owner)
    assert panel.get(WATCH).context["tab_key"] == "all"
    assert panel.get(WATCH, {"filter": "nonsense"}).context["tab_key"] == "all"


@pytest.mark.django_db
def test_the_filter_search_and_page_of_the_plans_stay_in_the_address(panel: Client) -> None:
    for idx in range(45):
        _named_plan(f"Streaming {idx:02d}", slug=f"stream-{idx}")
    _named_plan("Office Suite", slug="office")

    second = panel.get(WATCH, {"filter": "missing", "q": "streaming", "page": "2"})
    assert second.context["matched_count"] == 45
    assert len(second.context["unsupplied_groups"]) == 20
    assert second.context["page_obj"].number == 2
    following = parse_qs(urlsplit(f"{second.context['page_base']}3").query)
    assert following == {"filter": ["missing"], "q": ["streaming"], "page": ["3"]}
    assert f"{WATCH}?filter=missing&amp;q=streaming&amp;page=3" in second.content.decode()
    # The way back from a product leads to this very page of this very search.
    product_url = second.context["unsupplied_groups"][0]["product_url"]
    back = parse_qs(urlsplit(product_url).query)["return_to"][0]
    assert parse_qs(urlsplit(back).query) == {
        "filter": ["missing"],
        "q": ["streaming"],
        "page": ["2"],
    }
    # Another tab keeps the search, and a page past the end is the last one.
    for tab in second.context["tabs"]:
        assert "q=streaming" in tab["href"]
    assert panel.get(WATCH, {"filter": "missing", "page": "99"}).context["page_obj"].number == 3
    nothing = panel.get(WATCH, {"filter": "missing", "q": "zzzz"})
    assert nothing.context["matched_count"] == 0
    assert "پلنی با این فیلترها پیدا نکردیم" in nothing.content.decode()


@pytest.mark.django_db
def test_linked_plans_show_price_cost_and_profit_and_say_what_is_wrong(
    panel: Client, owner: User, settings: Any
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    good = _linked_plan(1, owner).plan
    losing = _named_plan("Losing One", slug="losing", cost_price=500_000, sale_price=600_000)
    _, item = _make_supplier_and_item(key="losing", product_id="losing", price="7", usd_price="7")
    supplier_watch.verify_plan_link(supplier_watch.add_plan_link(losing.pk, item.pk).pk, user=owner)

    page = panel.get(WATCH)
    rows = {row["plan"].pk: row for row in page.context["plan_rows"]}
    # The plan with a problem is read first.
    assert next(iter(rows)) == losing.pk
    assert rows[losing.pk]["margin_is_loss"] and rows[losing.pk]["margin_percent_display"] == "۱۷٪"
    assert rows[losing.pk]["driving_quote_display"] == "$7.00"
    assert any(issue["tone"] == "problem" for issue in rows[losing.pk]["issues"])
    assert not rows[good.pk]["margin_is_loss"] and not rows[good.pk]["issues"]
    body = page.content.decode()
    for figure in ("۶۰۰,۰۰۰ تومان", "۷۰۰,۰۰۰ تومان", "۱۰۰,۰۰۰ تومان"):
        assert figure in body

    below = panel.get(WATCH, {"filter": "below_cost"})
    assert [row["plan"].pk for row in below.context["plan_rows"]] == [losing.pk]
    assert below.context["tab_key"] == "attention"
    by_supplier = panel.get(WATCH, {"filter": "all", "q": "supplier linked_1"})
    assert [row["plan"].pk for row in by_supplier.context["plan_rows"]] == [good.pk]
    panel.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    english = panel.get(WATCH, {"filter": "below_cost"})
    assert english.context["plan_rows"][0]["margin_percent_display"] == "17%"


@pytest.mark.django_db
def test_the_plans_page_costs_the_same_with_many_plans(panel: Client, owner: User) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    for idx in range(3):
        _linked_plan(idx, owner, verified=idx % 2 == 0)
        _make_plan(slug=f"free-{idx}")
    before = {
        tab: _queries(panel, f"{WATCH}?filter={tab}") for tab in ("all", "attention", "missing")
    }
    for idx in range(3, 18):
        _linked_plan(idx, owner, verified=idx % 2 == 0)
        _make_plan(slug=f"free-{idx}")
    after = {tab: _queries(panel, f"{WATCH}?filter={tab}") for tab in before}
    assert after == before


@pytest.mark.django_db
def test_alerts_and_the_automatic_check_still_work_from_the_plans_page(
    panel: Client, owner: User
) -> None:
    link = _linked_plan(1, owner)
    alert = SupplierAlert.objects.create(
        dedupe_key="page-alert",
        kind=SupplierAlert.Kind.PRICE_HIKE,
        severity=SupplierAlert.Severity.URGENT,
        plan=link.plan,
        supplier=link.supplier_item.supplier,
        title=f"افزایش قیمت: {link.plan.product.name} — {link.plan.title}",
        status=SupplierAlert.Status.SENT,
        created_at=timezone.now(),
    )
    page = panel.get(WATCH, {"filter": "all", "q": "chatgpt"})
    body = page.content.decode()
    assert body.index('id="watch-plans-heading"') < body.index('id="watch-alerts-heading"')
    assert body.index('id="watch-alerts-heading"') < body.index('id="watch-settings"')
    entry = page.context["recent_alerts"][0]
    # A Latin name beside a Persian digit keeps its order only when each is isolated.
    assert entry["title"] == "افزایش قیمت: \u2068ChatGPT Plus\u2069، \u2068۱ ماهه\u2069"

    answer = panel.post(entry["ack_url"], {"next": page.context["alerts_list_url"]})
    assert answer["Location"] == f"{WATCH}?filter=all&q=chatgpt"
    alert.refresh_from_db()
    assert alert.acknowledged_at is not None

    settings_url = page.context["watch_settings_url"]
    panel.post(settings_url, {"watch_action": "resume", "next": WATCH})
    assert supplier_watch.get_watch_settings().watch_enabled is True
    panel.post(
        settings_url,
        {
            "watch_action": "save",
            "watch_enabled": "on",
            "watch_interval_minutes": "۳۰",
            "price_alert_threshold_percent": "4",
            "price_drop_alert_threshold_percent": "6",
            "next": WATCH,
        },
    )
    saved = supplier_watch.get_watch_settings()
    assert (saved.watch_enabled, saved.watch_interval_minutes) == (True, 30)
    assert (saved.price_alert_threshold_percent, saved.price_drop_alert_threshold_percent) == (4, 6)
    assert "هر ۳۰ دقیقه" in panel.get(WATCH).content.decode()


# One plan's review


@pytest.mark.django_db
def test_a_plan_without_a_supplier_says_so_and_leads_to_the_offers(panel: Client) -> None:
    plan = _make_plan(status=Product.Status.DRAFT)
    page = panel.get(_plan_url(plan))
    (step,) = page.context["decisions"]
    assert step["href"] == f"{OFFERS}?plan={plan.pk}"
    assert step["label"] == "پیدا کردن پیشنهاد"
    assert str(page.context["supply_label"]) == "بدون تأمین‌کننده"
    assert 'id="approve-sale"' not in page.content.decode()


@pytest.mark.django_db
def test_a_plan_review_lists_its_decisions_before_its_suppliers_and_prices(
    panel: Client, owner: User
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(cost_price=500_000, sale_price=600_000)
    _, primary = _make_supplier_and_item(price="7", usd_price="7")
    link = supplier_watch.add_plan_link(plan.pk, primary.pk)
    first = panel.get(_plan_url(plan))
    assert [step["href"] for step in first.context["decisions"]] == [f"#link-{link.pk}"]
    supplier_watch.verify_plan_link(link.pk, user=owner)
    _, backup = _make_supplier_and_item(key="backup", product_id="backup")
    second_link = supplier_watch.add_plan_link(plan.pk, backup.pk)

    page = panel.get(_plan_url(plan))
    steps = page.context["decisions"]
    assert [step["href"] for step in steps] == [
        f"#link-{second_link.pk}",
        "#watch-approval-heading",
    ]
    # Two offers of one supplier are told apart by their place in the order.
    assert steps[0]["text"].startswith("جایگزین ۱ (")
    assert "۱۰۰,۰۰۰ تومان" in steps[1]["text"] and steps[1]["tone"] == "problem"
    body = page.content.decode()
    order = [
        body.index(f'id="{part}"')
        for part in (
            "watch-plan-title",
            "watch-decisions-heading",
            "watch-chain-heading",
            "watch-approval-heading",
            "watch-history-heading",
        )
    ]
    assert order == sorted(order)
    for action in ("verify", "primary", "move", "remove"):
        assert page.context["link_cards"][1][f"{action}_url"]


@pytest.mark.django_db
def test_a_plan_review_keeps_the_way_back_through_its_actions(panel: Client, owner: User) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan()
    _, item = _make_supplier_and_item()
    link = supplier_watch.add_plan_link(plan.pk, item.pk)
    way_back = f"{WATCH}?filter=attention&q=chatgpt"

    page = panel.get(_plan_url(plan), {"return_to": way_back})
    assert page.context["back_url"] == way_back
    card = page.context["link_cards"][0]
    verified = panel.post(
        card["verify_url"],
        {
            "return_to": way_back,
            "expected_offer_fingerprint": card["eval"].current_offer_fingerprint,
            "expected_promise_fingerprint": card["eval"].current_promise_fingerprint,
        },
    )
    assert parse_qs(urlsplit(verified["Location"]).query)["return_to"] == [way_back]
    after = panel.get(verified["Location"])
    assert after.context["back_url"] == way_back
    approved = panel.post(
        after.context["approve_url"],
        {
            "return_to": way_back,
            "approval_token": after.context["approval_token"],
            "ref_link_id": link.pk,
            "new_cost_price": "1977800",
            "new_sale_price": "3850000",
            "promo_action": "keep",
        },
    )
    assert parse_qs(urlsplit(approved["Location"]).query)["return_to"] == [way_back]
    plan.refresh_from_db()
    assert plan.sale_price == Decimal(3_850_000)

    # The product and the plan open with the review as their own way back.
    last = panel.get(approved["Location"])
    for key in ("product_url", "plan_edit_url"):
        back = parse_qs(urlsplit(last.context[key]).query)["return_to"][0]
        assert urlsplit(back).path == _plan_url(plan)
    # The approval is now the newest line of the history.
    assert "۳,۸۵۰,۰۰۰" in " ".join(last.context["history"][0]["lines"])


@pytest.mark.django_db
@pytest.mark.parametrize("target", ["https://evil.example/", "//evil.example/admin/", "/account/"])
def test_a_plan_review_never_leads_back_out_of_the_panel(panel: Client, target: str) -> None:
    plan = _make_plan()
    page = panel.get(_plan_url(plan), {"return_to": target})
    assert page.context["back_url"] == WATCH
    assert "evil.example" not in page.content.decode()


@pytest.mark.django_db
def test_a_plan_review_costs_the_same_with_many_suppliers_and_alerts(
    panel: Client, owner: User
) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _make_plan()

    def grow(count: int) -> None:
        for _ in range(count):
            idx = PlanSupplierLink.objects.count()
            supplier, item = _make_supplier_and_item(key=f"many_{idx}", product_id=f"many-{idx}")
            link = supplier_watch.add_plan_link(plan.pk, item.pk)
            supplier_watch.verify_plan_link(link.pk, user=owner)
            SupplierAlert.objects.create(
                dedupe_key=f"many-{idx}",
                kind=SupplierAlert.Kind.PRICE_HIKE,
                plan=plan,
                supplier=supplier,
                title=f"هشدار {idx}",
                created_at=timezone.now(),
            )

    grow(2)
    before = _queries(panel, _plan_url(plan))
    grow(6)
    assert _queries(panel, _plan_url(plan)) == before


# The directory


@pytest.mark.django_db
def test_the_directory_filters_and_sorts_on_the_server(panel: Client, settings: Any) -> None:
    settings.SUPPLIER_CONNECTIONS = {
        key: {
            "profile_key": key,
            "adapter": "flat_catalog_v1",
            "products_url": f"https://{key}.example/v1/items",
            "balance_url": "",
            "api_key": f"key-{key}",
            "auth_header": "X-API-Key",
            "auth_scheme": "header",
            "catalog_mode": "full",
        }
        for key in ("fresh", "failed", "stale")
    }
    now = timezone.now()
    for order, (key, fetched, error) in enumerate(
        (("fresh", now, ""), ("manual", None, ""), ("stale", now - timedelta(days=2), "")), start=1
    ):
        SupplierSnapshot.objects.create(
            key=key, display_name=f"Shop {key}", fetched_at=fetched, last_error_code=error,
            sort_order=order,
        )  # fmt: skip
    SupplierSnapshot.objects.create(
        key="failed",
        display_name="Shop failed",
        fetched_at=now,
        last_error_code="timeout",
        sort_order=9,
    )

    def shown(**params: str) -> list[str]:
        page = panel.get(DIRECTORY, params)
        return [row["key"] for row in page.context["suppliers"] if not row["is_hidden"]]

    everything = shown()
    assert everything[0] == "failed" and set(everything) == {"fresh", "failed", "stale", "manual"}
    assert shown(sort="name") == ["failed", "fresh", "manual", "stale"]
    assert shown(status="attention") == ["failed"]
    assert shown(status="fresh") == ["fresh"]
    assert shown(q="shop stale") == ["stale"]
    assert shown(q="nobody") == []
    # An unknown value is the same as none.
    assert shown(status="nonsense", sort="nonsense") == everything

    page = panel.get(DIRECTORY, {"q": "shop", "status": "attention"})
    for tab in page.context["tabs"]:
        assert "q=shop" in tab["href"]
    body = page.content.decode()
    detail = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "failed"})
    assert f'href="{detail}"' in body
    assert supplier_feed.error_message("timeout") in body
    assert "پاک کردن فیلترها" in panel.get(DIRECTORY, {"q": "nobody"}).content.decode()


# The changes


@pytest.mark.django_db
def test_changes_are_grouped_by_day_with_the_old_and_the_new_price(panel: Client) -> None:
    supplier, _ = _make_supplier_and_item()
    now = timezone.now()
    _change(supplier, "offer-1", detected_at=now)
    _change(supplier, "vnd", new_currency="VND", detected_at=now - timedelta(days=1))
    _change(
        supplier,
        "sold",
        kind=SupplierItemChange.Kind.OUT_OF_STOCK,
        new_price_amount=Decimal("8.0000"),
        old_stock_status="in_stock",
        new_stock_status="out_of_stock",
        detected_at=now - timedelta(days=5),
    )
    page = panel.get(CHANGES)
    days = page.context["days"]
    assert [[change["product_id"] for change in day["changes"]] for day in days] == [
        ["offer-1"],
        ["vnd"],
        ["sold"],
    ]
    assert days[0]["label"].startswith("امروز، ") and days[1]["label"].startswith("دیروز، ")
    drop, other_currency, sold = page.context["changes"]
    assert drop["price_change"] == {"label": "۲۵٪ کمتر", "tone": "done"}
    # Two currencies do not compare.
    assert other_currency["price_change"] is None
    assert not sold["price_moved"] and sold["stock_moved"]
    body = page.content.decode()
    assert "از \u2066$8.00\u2069 به \u2066$6.00\u2069" in body


@pytest.mark.django_db
def test_a_change_leads_to_its_offer_and_to_the_plan_that_sells_it(
    panel: Client, owner: User
) -> None:
    link = _linked_plan(1, owner)
    supplier = link.supplier_item.supplier
    SupplierItem.objects.update(search_text="linked-offer-1")
    _change(supplier, link.supplier_item.product_id)
    _change(supplier, "gone")
    # Another supplier's offer may carry the same number, and that one supplies no plan.
    other, _ = _make_supplier_and_item(key="other", product_id=link.supplier_item.product_id)
    _change(other, link.supplier_item.product_id)

    page = panel.get(CHANGES, {"kind": "price_drop"})
    by_offer = {(c["supplier_label"], c["product_id"]): c for c in page.context["changes"]}
    linked = by_offer.pop((supplier.label, link.supplier_item.product_id))
    assert all(change["plans"] == [] for change in by_offer.values())
    # An offer that has left the list has no page to open there.
    assert by_offer[(supplier.label, "gone")]["item_offer_url"] == ""
    assert "دیگر در فهرست نیست" in page.content.decode()
    (plan,) = linked["plans"]
    assert urlsplit(plan["url"]).path == _plan_url(link.plan)
    assert parse_qs(urlsplit(plan["url"]).query)["return_to"] == [f"{CHANGES}?kind=price_drop"]
    assert panel.get(plan["url"]).context["back_url"] == f"{CHANGES}?kind=price_drop"
    offers = panel.get(linked["item_offer_url"])
    assert [offer["product_id"] for offer in offers.context["offers"]] == [
        link.supplier_item.product_id
    ]

    only_linked = panel.get(CHANGES, {"linked": "1", "supplier": supplier.key})
    assert only_linked.context["matched_count"] == 1
    # Each filter in use can be dropped alone.
    chips = {chip["label"]: chip["href"] for chip in only_linked.context["chips"]}
    assert chips[supplier.label] == f"{CHANGES}?linked=1"
    assert chips["فقط پیشنهادهای وصل به پلن"] == f"{CHANGES}?supplier={supplier.key}"


@pytest.mark.django_db
def test_the_changes_page_costs_the_same_with_many_changes_and_plans(
    panel: Client, owner: User
) -> None:
    def grow(start: int, stop: int) -> None:
        for idx in range(start, stop):
            link = _linked_plan(idx, owner)
            _change(link.supplier_item.supplier, link.supplier_item.product_id)

    grow(0, 3)
    before = _queries(panel, CHANGES), _queries(panel, f"{CHANGES}?linked=1")
    grow(3, 18)
    assert (_queries(panel, CHANGES), _queries(panel, f"{CHANGES}?linked=1")) == before


# In a browser


def _seed_long_names() -> Plan:
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _named_plan("Extraordinarily Long Product Name For Teams And Families", slug="long")
    _named_plan("Unsupplied" + "x" * 60, slug="unsupplied", status=Product.Status.DRAFT)
    supplier, item = _make_supplier_and_item(name="Offer " + "unbroken" * 14)
    SupplierSnapshot.objects.filter(pk=supplier.pk).update(
        display_name="Supplier " + "w" * 70, handle="@" + "h" * 60, last_error_code="timeout"
    )
    supplier_watch.add_plan_link(plan.pk, item.pk)
    _change(supplier, item.product_id, item_name=item.name)
    SupplierAlert.objects.create(
        dedupe_key="long-alert",
        kind=SupplierAlert.Kind.PRICE_HIKE,
        plan=plan,
        supplier=supplier,
        title="هشدار " + "z" * 90,
        last_error="e" * 80,
        status=SupplierAlert.Status.FAILED,
        created_at=timezone.now(),
    )
    return plan


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [320, 390, 1440])
def test_the_supply_pages_fit_the_screen_and_the_finger(
    open_panel: Callable[..., Page], width: int
) -> None:
    plan = _seed_long_names()
    for path in (DIRECTORY, CHANGES, WATCH, f"{WATCH}?filter=missing", _plan_url(plan)):
        page = open_panel(path, width=width)
        overflow = page.evaluate(
            "document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert overflow <= 0, f"{path} is {overflow}px wider than {width}px"
        small = page.evaluate(
            """() => [...document.querySelectorAll('.supplier-page :is(button, .supplier-btn, summary, select, input:not([type=hidden], [type=checkbox], [type=radio]))')]
              .filter((el) => el.checkVisibility())
              .map((el) => [el.outerHTML.slice(0, 90), el.getBoundingClientRect().height])
              .filter(([, height]) => height < 43.5)"""
        )
        assert small == [], path


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_the_directory_and_its_filters_work_when_their_script_does_not_load(
    browser: Browser, live_server: Any
) -> None:
    _seed_long_names()
    _make_supplier_and_item(key="healthy", product_id="healthy")
    operator = User.objects.create_superuser("no-script@example.test")
    client = Client()
    client.force_login(operator)
    context = browser.new_context()
    try:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.route("**/supplier-catalog*.js*", lambda route: route.abort())
        page.goto(live_server.url + DIRECTORY)
        rows = page.locator("tr[data-dir-row]:visible")
        expect(rows).to_have_count(2)
        page.fill("#supplier-dir-q", "healthy")
        page.locator("[data-dir-submit]").click()
        expect(rows).to_have_count(1)
        assert "q=healthy" in page.url
    finally:
        context.close()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_a_link_to_a_closed_section_opens_it_from_the_keyboard(
    open_panel: Callable[..., Page],
) -> None:
    _seed_long_names()
    page = open_panel(WATCH)
    expect(page.locator("#watch-interval")).to_be_hidden()
    page.locator('a[href="#watch-settings"]').focus()
    page.keyboard.press("Enter")
    expect(page.locator("#watch-interval")).to_be_visible()
    page.locator("#watch-interval").fill("45")
    with page.expect_navigation():
        page.keyboard.press("Enter")
    assert supplier_watch.get_watch_settings().watch_interval_minutes == 45
