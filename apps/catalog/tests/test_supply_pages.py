"""The supplier directory, the offer changes, the plans' supply list and one plan's review."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from html import unescape
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.html import escape
from playwright.sync_api import Browser, Page, expect

from apps.accounts.models import User
from apps.catalog import supplier_admin, supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    Product,
    SupplierAlert,
    SupplierItem,
    SupplierItemChange,
    SupplierRefreshJob,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.catalog.promise_history import promise_changes
from apps.catalog.tests.test_admin import form_of
from apps.catalog.tests.test_admin_browser import browser_cookies
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_supplier_watch import _make_plan, _make_supplier_and_item
from apps.catalog.tests.test_supplier_worker import _configure_primary
from apps.core.panel_links import with_return_to

DIRECTORY = reverse("admin:catalog_product_supplier")
CHANGES = reverse("admin:catalog_product_supplier_changes")
WATCH = reverse("admin:catalog_product_supplier_watch")
RATE = reverse("admin:catalog_product_supplier_rate")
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


def _evaluated(link: PlanSupplierLink) -> supplier_watch.LinkUsability:
    fresh = PlanSupplierLink.objects.select_related("plan__product", "supplier_item__supplier").get(
        pk=link.pk
    )
    return supplier_watch.evaluate_link_usability(fresh, fresh.plan)


def _notices(client: Client) -> list[str]:
    return [str(message) for message in client.get(DIRECTORY).context["messages"]]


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
        # The offers know the filtered list they were opened from.
        address = with_return_to(f"{OFFERS}?plan={plan.pk}", f"{WATCH}?filter=missing")
        assert listed[plan.pk] == address
        assert f'href="{address}"'.replace("&", "&amp;") in page.content.decode()
    assert page.content.decode().count(">انتخاب تأمین‌کننده<") == len(listed)
    # A plan is chosen from the list, not from a select with every plan and every offer.
    assert 'name="plan_id"' not in page.content.decode()

    only_drafts = panel.get(WATCH, {"filter": "missing", "status": "draft"})
    assert [g["product"].name for g in only_drafts.context["unsupplied_groups"]] == ["Alpha Draft"]


@pytest.mark.django_db
def test_the_plans_page_opens_on_the_list_that_has_something_to_do(
    panel: Client, owner: User
) -> None:
    """One finished plan hid the 438 that had no supplier behind another tab."""
    empty = panel.get(WATCH)
    assert empty.context["tab_key"] == "all"
    assert "هنوز هیچ پلنی تأمین‌کننده ندارد" in empty.content.decode()
    _linked_plan(1, owner)
    assert panel.get(WATCH).context["tab_key"] == "all"
    _make_plan(slug="waiting")
    assert panel.get(WATCH).context["tab_key"] == "missing"
    _linked_plan(2, owner, verified=False)
    assert panel.get(WATCH).context["tab_key"] == "attention"
    assert panel.get(WATCH, {"filter": "nonsense"}).context["tab_key"] == "attention"


@pytest.mark.django_db
def test_the_filter_search_and_page_of_the_plans_stay_in_the_address(panel: Client) -> None:
    for idx in range(45):
        _named_plan(f"Streaming {idx:02d}", slug=f"stream-{idx}")
    _named_plan("Office Suite", slug="office")

    second = panel.get(WATCH, {"filter": "missing", "q": "streaming", "page": "2"})
    assert second.context["matched_count"] == 45
    assert len(second.context["unsupplied_groups"]) == 20
    assert second.context["pager"]["now"] == 2
    following = parse_qs(urlsplit(second.context["pager"]["next"]).query)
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
    assert panel.get(WATCH, {"filter": "missing", "page": "99"}).context["pager"]["now"] == 3
    # Each thing that narrows the list is named by its field and can be dropped alone.
    both = panel.get(WATCH, {"filter": "missing", "q": "streaming", "status": "active"})
    assert [chip["label"] for chip in both.context["chips"]] == [
        "جستجو: streaming",
        "وضعیت محصول: منتشرشده",
    ]
    assert both.context["chips"][0]["href"] == f"{WATCH}?filter=missing&status=active"
    nothing = panel.get(WATCH, {"filter": "missing", "q": "zzzz"})
    assert nothing.context["matched_count"] == 0
    assert "پلنی پیدا نکردیم" in nothing.content.decode()


@pytest.mark.django_db
def test_linked_plans_show_price_cost_and_profit_and_say_what_is_wrong(
    panel: Client, owner: User, settings: Any
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    good = _linked_plan(1, owner).plan
    losing = _named_plan("Losing One", slug="losing", cost_price=500_000, sale_price=600_000)
    _, item = _make_supplier_and_item(key="losing", product_id="losing", price="7", usd_price="7")
    supplier_watch.verify_plan_link(supplier_watch.add_plan_link(losing.pk, item.pk).pk, user=owner)

    page = panel.get(WATCH, {"filter": "all"})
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
        title=f"افزایش قیمت: {link.plan.product.name} · {link.plan.title}",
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


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        # As it is written today, as it was written before, and one that names its supplier.
        ("هشدار: {plan} · ۱ ماهه", "هشدار: \u2068{plan}\u2069، \u2068۱ ماهه\u2069"),
        ("هشدار: {plan} — ۱ ماهه", "هشدار: \u2068{plan}\u2069، \u2068۱ ماهه\u2069"),
        ("خطای کیف پول: {supplier}", "خطای کیف پول: \u2068{supplier}\u2069"),
    ],
)
def test_a_latin_name_in_an_alert_does_not_turn_its_words_around(
    panel: Client, owner: User, stored: str, shown: str
) -> None:
    link = _linked_plan(1, owner)
    names = {"plan": link.plan.product.name, "supplier": link.supplier_item.supplier.label}
    SupplierAlert.objects.create(
        dedupe_key="named",
        kind=SupplierAlert.Kind.PRICE_HIKE,
        severity=SupplierAlert.Severity.INFO,
        plan=link.plan,
        supplier=link.supplier_item.supplier,
        title=stored.format(**names),
        status=SupplierAlert.Status.SENT,
        created_at=timezone.now(),
    )
    title = shown.format(**names)
    assert title in [entry["title"] for entry in panel.get(WATCH).context["recent_alerts"]]
    # The plan's own history tells it the same way.
    history = panel.get(_plan_url(link.plan)).context["history"]
    assert title in [line for event in history for line in event["lines"]]


@pytest.mark.django_db
def test_an_alert_on_the_second_page_leads_back_to_that_page(panel: Client, owner: User) -> None:
    link = _linked_plan(1, owner)
    for idx in range(45):
        SupplierAlert.objects.create(
            dedupe_key=f"alert-{idx}",
            kind=SupplierAlert.Kind.PRICE_HIKE,
            severity=SupplierAlert.Severity.INFO,
            plan=link.plan,
            supplier=link.supplier_item.supplier,
            title=f"افزایش قیمت {idx}",
            status=SupplierAlert.Status.FAILED,
            created_at=timezone.now(),
        )
    address = f"{WATCH}?filter=all&alerts=all&alerts_page=2"
    page = panel.get(address)
    assert page.context["alerts_pager"]["now"] == 2
    entry = page.context["recent_alerts"][0]
    for action in ("ack_url", "retry_url"):
        answer = panel.post(entry[action], {"next": page.context["alerts_list_url"]})
        assert answer["Location"] == address
    # The pager adds the page to the address once, and not beside the page it is on.
    assert page.context["alerts_pager"]["next"].count("alerts_page=") == 1


@pytest.mark.django_db
def test_saving_the_check_settings_never_moves_its_switch(panel: Client) -> None:
    """A page left open in another tab still says how the switch stood when it was opened."""
    url = panel.get(WATCH).context["watch_settings_url"]
    boxes = {
        "watch_interval_minutes": "20",
        "price_alert_threshold_percent": "4",
        "price_drop_alert_threshold_percent": "6",
    }
    panel.post(url, {"watch_action": "resume"})
    panel.post(url, {"watch_action": "save", **boxes})
    assert supplier_watch.get_watch_settings().watch_enabled is True
    panel.post(url, {"watch_action": "pause"})
    panel.post(url, {"watch_action": "save", "watch_enabled": "on", **boxes})
    saved = supplier_watch.get_watch_settings()
    assert (saved.watch_enabled, saved.watch_interval_minutes) == (False, 20)
    assert 'name="watch_enabled"' not in panel.get(WATCH).content.decode()


@pytest.mark.django_db
def test_a_refused_check_setting_keeps_what_was_typed_beside_its_reason(panel: Client) -> None:
    here = f"{WATCH}?filter=all&q=chatgpt"
    url = panel.get(here).context["watch_settings_url"]
    answer = panel.post(
        url,
        {
            "watch_action": "save",
            "watch_interval_minutes": "3",
            "price_alert_threshold_percent": "7",
            "price_drop_alert_threshold_percent": "abc",
            "next": here,
        },
    )
    assert answer.status_code == 400
    fields = {field["name"]: field for field in answer.context["settings_fields"]}
    assert [field["value"] for field in fields.values()] == ["3", "7", "abc"]
    # Every refused box says so under itself, by the label it has on the page.
    interval = fields["watch_interval_minutes"]["error"]
    assert interval == "مقدار «فاصله‌ی بررسی‌ها (دقیقه)» باید عددی بین ۵ و ۱۲۰ باشد."
    assert "هشدار کاهش قیمت (درصد)" in fields["price_drop_alert_threshold_percent"]["error"]
    assert not fields["price_alert_threshold_percent"]["error"]
    body = answer.content.decode()
    assert body.count("data-focus-on-load") == 1 and body.count('aria-invalid="true"') == 2
    # The same list stands around it, and its address opens the list again.
    assert (
        answer.context["q"] == "chatgpt" and f'data-posted="{here}"'.replace("&", "&amp;") in body
    )
    assert supplier_watch.get_watch_settings().watch_interval_minutes == 15
    assert panel.get(url)["Location"] == WATCH


# One plan's review


@pytest.mark.django_db
def test_a_plan_without_a_supplier_says_so_and_leads_to_the_offers(panel: Client) -> None:
    plan = _make_plan(status=Product.Status.DRAFT)
    page = panel.get(_plan_url(plan))
    (step,) = page.context["decisions"]
    assert step["href"] == with_return_to(f"{OFFERS}?plan={plan.pk}", _plan_url(plan))
    assert step["label"] == "انتخاب تأمین‌کننده"
    assert str(page.context["supply_label"]) == "بدون تأمین‌کننده"
    body = page.content.decode()
    assert 'id="approve-sale"' not in body
    # Its one task stands first, where the suppliers will be; the price part says what it needs.
    work = body.split('id="watch-plan-title"', 1)[1]
    headings = re.findall(r'<h2 id="([^"]+)"', work)
    assert headings == ["watch-chain-heading", "watch-approval-heading"]
    assert work.index("watch-chain-heading") < work.index(step["text"])
    assert 'id="plan-suppliers"' in work and 'id="watch-approval-heading"' in work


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
def test_an_action_on_a_supplier_of_the_plan_opens_the_plan_at_its_card(
    panel: Client, owner: User
) -> None:
    first = _linked_plan(1, owner)
    _, item = _make_supplier_and_item(key="second", product_id="second")
    second = supplier_watch.add_plan_link(first.plan_id, item.pk)
    cards = {
        card["link"].pk: card for card in panel.get(_plan_url(first.plan)).context["link_cards"]
    }
    card = cards[second.pk]
    for action, sent in (("primary_url", {}), ("move_url", {"direction": "down"})):
        answer = panel.post(card[action], sent)
        assert answer["Location"] == f"{_plan_url(first.plan)}#link-{second.pk}", action
    removed = panel.post(card["remove_url"])
    assert removed["Location"] == f"{_plan_url(first.plan)}#plan-suppliers"


@pytest.mark.django_db
def test_a_new_discount_price_is_never_left_out_without_a_word(panel: Client, owner: User) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    link = _linked_plan(1, owner)
    plan = link.plan
    plan.promo_price = Decimal(3_000_000)
    plan.promo_ends_at = timezone.now() - timedelta(days=1)
    plan.save()
    page = panel.get(_plan_url(plan))
    assert "مشتری آن را نمی‌بیند" in page.content.decode()
    sent = {
        "approval_token": page.context["approval_token"],
        "ref_link_id": link.pk,
        "new_cost_price": "1977800",
        "new_sale_price": "3850000",
        "promo_action": "keep",
        "promo_shown": page.context["price_form"]["shown_promo"],
        "new_promo_price": "2900000",
    }
    refused = panel.post(page.context["approve_url"], sent)
    assert refused.status_code == 400
    assert "تغییر قیمت تخفیفی" in refused.context["approval_error"]
    assert refused.context["price_form"]["promo"] == "2900000"
    plan.refresh_from_db()
    assert (plan.promo_price, plan.sale_price) == (3_000_000, 3_800_000)

    # The box left as it was is no second answer.
    kept = panel.post(page.context["approve_url"], {**sent, "new_promo_price": "3000000"})
    assert kept.status_code == 302
    plan.refresh_from_db()
    assert (plan.promo_price, plan.sale_price) == (3_000_000, 3_850_000)


@pytest.mark.django_db
def test_a_refused_price_is_said_beside_its_form_on_an_address_that_opens(
    panel: Client, owner: User
) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    link = _linked_plan(1, owner)
    page = panel.get(_plan_url(link.plan))
    refused = panel.post(
        page.context["approve_url"],
        {
            "approval_token": page.context["approval_token"],
            "ref_link_id": link.pk,
            "new_cost_price": "1977800",
            "new_sale_price": "1000000",
            "promo_action": "keep",
        },
    )
    assert refused.status_code == 400
    body = refused.content.decode()
    # Taken to the reader, and only there: once, beside the box it is about.
    assert body.count("data-focus-on-load") == 1
    assert body.index("data-focus-on-load") > body.index('id="watch-approval-heading"')
    assert refused.context["price_form"]["sale"] == "1000000"
    assert f'data-posted="{_plan_url(link.plan)}"' in body
    again = panel.get(page.context["approve_url"])
    assert (again.status_code, again["Location"]) == (302, _plan_url(link.plan))


@pytest.mark.django_db
def test_a_comparison_that_cannot_be_confirmed_asks_for_another_offer(
    panel: Client, owner: User
) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    link = _linked_plan(1, owner, verified=False)
    Product.objects.filter(pk=link.plan.product_id).update(
        delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT
    )
    page = panel.get(_plan_url(link.plan))
    (step,) = page.context["decisions"]
    (card,) = page.context["link_cards"]
    assert step["label"] == "انتخاب پیشنهاد دیگر" and step["tone"] == "problem"
    assert step["href"].startswith(f"{OFFERS}?plan={link.plan_id}&")
    assert card["blockers"] and card["blockers"][0] in step["text"]
    assert not card["issues"]
    body = page.content.decode()
    assert "مانع تأیید" in body and card["verify_url"] not in body
    assert f"{page.context['delivery_url']}".endswith("#section-delivery")

    # Home counts it as what it is, and not among those that wait for a yes.
    jobs = {job.key: job for job in panel.get(reverse("admin:index")).context["work"]["jobs"]}
    assert jobs["misfits"].count == 1 and jobs["misfits"].url == _plan_url(link.plan)
    assert "unverified" not in jobs


@pytest.mark.django_db
def test_a_save_that_ends_a_confirmation_says_so_and_names_what_changed(
    panel: Client, owner: User
) -> None:
    link = _linked_plan(1, owner)
    plan = link.plan
    offers = f"{OFFERS}?q=chatgpt#offer-{link.supplier_item_id}"
    form = reverse("admin:catalog_plan_change", args=[plan.pk])

    # A price is no promise: the confirmation stays and nothing is said about it.
    panel.post(form, form_of(panel, form, "plan_form") | {"sale_price": "3900000"})
    assert supplier_watch.link_state(_evaluated(link)).key == "ready"
    assert not [text for text in _notices(panel) if "دوباره تأیید شود" in text]

    answer = panel.post(
        with_return_to(form, offers),
        form_of(panel, form, "plan_form") | {"duration_days": "60", "return_to": offers},
    )
    assert answer.status_code == 302
    assert supplier_watch.link_state(_evaluated(link)).key == "drifted"
    (notice,) = [text for text in _notices(panel) if "دوباره تأیید شود" in text]
    assert "شرایط پلن" in notice and "مقایسه و تأیید" in notice
    # The work goes on in the offers, so the link leads to the offer and back to that list.
    offer = reverse("admin:catalog_product_supplier_offer", args=[link.supplier_item_id])
    assert f'href="{offer}?next=' in notice

    (card,) = panel.get(_plan_url(plan)).context["link_cards"]
    assert card["changed_fields"] == [str(Plan._meta.get_field("duration_days").verbose_name)]


@pytest.mark.django_db
def test_a_change_written_down_under_the_plans_old_name_order_is_still_found(owner: User) -> None:
    """History keeps a plan as it was then written, «۱ ماهه، ChatGPT Plus»: the plan first."""
    # Read again: the confirmation was written after this link was made.
    link = PlanSupplierLink.objects.get(pk=_linked_plan(1, owner).pk)
    plan = Plan.objects.select_related("product").get(pk=link.plan_id)
    duration = Plan._meta.get_field("duration_days").verbose_name
    with translation.override(None):
        written = str(duration)
    for name in (f"{plan.title}، \u2068{plan.product}\u2069", str(plan)):
        LogEntry.objects.all().delete()
        LogEntry.objects.create(
            user=owner,
            content_type=ContentType.objects.get_for_model(Product),
            object_id=str(plan.product_id),
            object_repr=str(plan.product),
            action_flag=CHANGE,
            change_message=json.dumps(
                [{"changed": {"name": "پلن", "object": name, "fields": [written]}}]
            ),
        )
        assert promise_changes([link]) == {link.pk: [str(duration)]}, name


@pytest.mark.django_db
def test_a_product_save_names_the_plans_to_confirm_again_in_one_notice(
    panel: Client, owner: User
) -> None:
    link = _linked_plan(1, owner)
    product = link.plan.product
    second = Plan.objects.create(
        product=product,
        title="۳ ماهه",
        duration_days=90,
        cost_price=Decimal(5_000_000),
        sale_price=Decimal(9_000_000),
        input_type=Plan.InputType.NONE,
        telegram_required=False,
    )
    other = supplier_watch.add_plan_link(second.pk, link.supplier_item_id)
    supplier_watch.verify_plan_link(other.pk, user=owner)
    form = reverse("admin:catalog_product_change", args=[product.pk])
    answer = panel.post(form, form_of(panel, form) | {"delivery_hours": "7"})
    assert answer.status_code == 302, answer.context["errors"]
    (notice,) = [text for text in _notices(panel) if "دوباره تأیید شود" in text]
    assert "شرایط ۲ پلن" in notice and "filter=attention" in notice
    (card,) = panel.get(_plan_url(second)).context["link_cards"]
    assert card["state"].key == "drifted" and card["changed_fields"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("typed", "tone", "told"),
    [
        ("300000", "success", "نرخ تتر از ۲۹۰,۰۰۰ تومان به ۳۰۰,۰۰۰ تومان تغییر کرد."),
        ("29000", "warning", "نرخ تتر از ۲۹۰,۰۰۰ تومان به ۲۹,۰۰۰ تومان تغییر کرد."),
        ("290000", "success", "نرخ مشترک تتر روی ۲۹۰,۰۰۰ تومان ذخیره شد."),
    ],
)
def test_a_new_rate_is_told_beside_the_old_one(
    panel: Client, typed: str, tone: str, told: str
) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    page = panel.post(RATE, {"usdt_rate": typed, "next": WATCH}, follow=True)
    (message,) = page.context["messages"]
    assert message.level_tag == tone and str(message).startswith(told)


@pytest.mark.django_db
def test_a_refused_rate_comes_back_in_its_open_box(panel: Client, owner: User) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _linked_plan(1, owner).plan
    for address in (WATCH, _plan_url(plan), OFFERS, DIRECTORY):
        page = panel.post(RATE, {"usdt_rate": "abc", "next": address}, follow=True)
        assert not list(page.context["messages"]), address
        body = page.content.decode()
        box = re.search(r"<details class=\"supply-rate\"(.*?)</details>", body, re.S)
        assert box is not None and " open" in box[1].split(">", 1)[0]
        assert 'value="abc"' in box[1] and "data-focus-on-load" in box[1]
        assert "data-rate-server-error" in box[1]
        # Told once: the next page has the saved rate again.
        again = panel.get(address).content.decode()
        assert 'value="abc"' not in again and "data-rate-server-error" not in again
    assert supplier_feed.get_shared_usdt_rate() == 290_000


@pytest.mark.django_db
def test_a_queued_refresh_names_its_supplier(
    panel: Client, owner: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = _linked_plan(1, owner)
    supplier = link.supplier_item.supplier
    monkeypatch.setattr(supplier_feed, "enqueue_supplier_refresh", lambda key: None)
    address = reverse("admin:catalog_product_supplier_refresh_one", args=[supplier.key])
    page = panel.post(address, {"next": _plan_url(link.plan)}, follow=True)
    (message,) = page.context["messages"]
    assert supplier.label in str(message) and "در صف دریافت است" in str(message)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("read", "failed", "level", "told"),
    [
        (3, 0, "success", "به‌روزرسانی تمام شد. ۳ فهرست به‌روز شد."),
        (
            2,
            1,
            "warning",
            "به‌روزرسانی تمام شد. ۲ فهرست به‌روز شد و دریافت ۱ فهرست ناموفق بود.",
        ),
        (0, 3, "error", "به‌روزرسانی تمام شد، ولی دریافت ۳ فهرست ناموفق بود."),
    ],
)
def test_the_end_of_a_refresh_says_how_many_lists_came(
    panel: Client, read: int, failed: int, level: str, told: str
) -> None:
    """The progress went away by itself, and what had failed was found only by looking for it."""
    batch, status = "a" * 32, SupplierRefreshJob.Status
    for number, state in enumerate([status.SUCCEEDED] * read + [status.FAILED] * failed):
        supplier = SupplierSnapshot.objects.create(key=f"list{number}")
        SupplierRefreshJob.objects.create(
            supplier=supplier, token=f"job{number}", batch_id=batch, status=state
        )
    for page in (DIRECTORY, OFFERS):
        (message,) = panel.get(page, {"batch": batch}).context["messages"]
        assert (message.level_tag, str(message)) == (level, told), page
    # One list still waits, so nothing is over.
    SupplierRefreshJob.objects.filter(supplier__key="list0").update(status=status.QUEUED)
    assert not list(panel.get(DIRECTORY, {"batch": batch}).context["messages"])


@pytest.mark.django_db
def test_the_supply_pages_say_that_no_list_is_read_in_place_of_a_progress(
    panel: Client, settings: Any
) -> None:
    supplier, _ = _make_supplier_and_item(key="primary")
    # Cut off in the middle of its work, the program leaves a refresh that still reads as running.
    SupplierRefreshJob.objects.create(
        supplier=supplier,
        token="cut-off",  # noqa: S106
        batch_id="b" * 32,
        status=SupplierRefreshJob.Status.RUNNING,
    )
    own_page = reverse("admin:catalog_product_supplier_detail", args=[supplier.key])
    start = f"{reverse('admin:notifications_messaging_status')}#background"

    def notice(page: str) -> bool:
        body = panel.get(page).content.decode()
        found = re.search(r"<section[^>]* data-updates-off( hidden)?>(.*?)</section>", body, re.S)
        assert found and f'href="{start}"' in found[2], page
        return found[1] is None

    def progress(page: str) -> str:
        body = panel.get(page).content.decode()
        found = re.search(r"<span[^>]* data-supplier-job-banner[^>]*?( hidden)?>([^<]*)<", body)
        assert found, page
        return "" if found[1] else found[2]

    def flag() -> bool:
        return panel.get(reverse("admin:catalog_product_supplier_status")).json()["updates_off"]

    _configure_primary(settings)
    plan = _make_plan()
    waiting = (WATCH, _plan_url(plan))
    assert not any(notice(page) for page in waiting)
    for page in (DIRECTORY, OFFERS):
        assert not notice(page)
        assert progress(page) == "در حال به‌روزرسانی · ۰ از ۱ انجام شد"
    assert not notice(own_page) and progress(own_page) == "در حال دریافت"
    assert flag() is False
    cache.clear()
    for page in (DIRECTORY, OFFERS):
        assert notice(page)
        # What waits is counted; nothing says that it moves.
        assert progress(page) == "۱ فهرست در صف"
    assert notice(own_page) and progress(own_page) == ""
    # A price is recorded on a fresh list, so the pages of the plans say it too.
    assert all(notice(page) for page in waiting)
    assert flag() is True
    # Nothing waits for the program on the page of a supplier without a connection.
    other, _ = _make_supplier_and_item(key="by-hand")
    by_hand = reverse("admin:catalog_product_supplier_detail", args=[other.key])
    assert "data-updates-off" not in panel.get(by_hand).content.decode()
    # A shop without a connection reads no list, so nothing is off there.
    settings.SUPPLIER_CONNECTIONS = {}
    assert not any(notice(page) for page in (DIRECTORY, OFFERS, *waiting))
    assert flag() is False


@pytest.mark.django_db
@pytest.mark.parametrize("is_off", [False, True])
def test_a_refresh_is_promised_soon_only_while_its_program_runs(
    panel: Client, settings: Any, is_off: bool
) -> None:
    _configure_primary(settings)
    supplier, _ = _make_supplier_and_item(key="primary", last_error_code="timeout")
    if is_off:
        cache.clear()
    refresh_all = reverse("admin:catalog_product_supplier_refresh_all")
    own_page = reverse("admin:catalog_product_supplier_detail", args=[supplier.key])
    label = f"\u2068{supplier.label}\u2069"
    in_the_queue = f"فهرست {label} در صف ماند، چون به‌روزرسانی تأمین‌کننده‌ها متوقف است."
    # Each press with what it is answered while nothing carries it out.
    for address, data, still_waiting, waits in (
        (refresh_all, {}, False, "درخواست به‌روزرسانی ۱ تأمین‌کننده ثبت شد."),
        (refresh_all, {}, True, "۱ فهرست از قبل در صف دریافت است."),
        (
            reverse("admin:catalog_product_supplier_retry_failed"),
            {},
            False,
            "تلاش دوباره برای ۱ تأمین‌کننده ثبت شد.",
        ),
        (
            reverse("admin:catalog_product_supplier_refresh_one", args=[supplier.key]),
            {},
            False,
            in_the_queue,
        ),
        (own_page, {"action": "refresh"}, False, "درخواست به‌روزرسانی ثبت شد."),
        (own_page, {"action": "refresh"}, True, "این فهرست از قبل در صف دریافت است."),
    ):
        if not still_waiting:
            # Free again, as if its last refresh were long over.
            SupplierSnapshot.objects.update(refresh_token="", last_attempted_at=None)
        (message,) = panel.post(address, data, follow=True).context["messages"]
        if is_off:
            assert str(message) == waits
        else:
            assert re.search("چند (?:دقیقه|ثانیه)‌ی دیگر", str(message)), message


@pytest.mark.django_db
def test_one_problem_is_told_once_with_one_button(panel: Client, owner: User) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    link = _linked_plan(1, owner)
    supplier = link.supplier_item.supplier
    supplier.fetched_at = timezone.now() - timedelta(hours=9)
    supplier.save(update_fields=["fetched_at"])
    page = panel.get(_plan_url(link.plan))
    (step,), (card,) = page.context["decisions"], page.context["link_cards"]
    reason = str(supplier_watch.USABILITY_REASON_LABELS["catalog_stale"])
    assert step["text"].endswith(reason)
    assert not card["issues"]
    body = page.content.decode()
    assert body.count(reason) == 1
    assert body.count(f'action="{card["refresh_url"]}"') == int(bool(card["refresh_url"]))
    # The last figure is known, and says that it is the last one.
    assert page.context["margin_display"] == ""
    assert page.context["margin_note"].startswith("آخرین برآورد: سود ")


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


def _connections(*keys: str) -> dict[str, dict[str, str]]:
    return {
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
        for key in keys
    }


@pytest.mark.django_db
def test_the_directory_filters_and_sorts_on_the_server(panel: Client, settings: Any) -> None:
    settings.SUPPLIER_CONNECTIONS = _connections("fresh", "failed", "stale")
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
    # A supplier's page leads back to its row of the list as it is filtered here.
    row = next(row for row in page.context["suppliers"] if row["key"] == "failed")
    assert escape(row["detail_url"]) in body
    assert urlsplit(row["detail_url"]).path == detail
    back = parse_qs(urlsplit(row["detail_url"]).query)["return_to"][0]
    assert back == f"{page.context['return_url']}#supplier-failed" and "q=shop" in back
    assert supplier_feed.error_message("timeout") in body
    assert "پاک کردن جستجو و فیلترها" in panel.get(DIRECTORY, {"q": "nobody"}).content.decode()


@pytest.mark.django_db
def test_the_directory_has_a_wallet_column_once_a_balance_is_recorded(panel: Client) -> None:
    """«ثبت نشده» stood in every row of a shop whose suppliers have no wallet."""
    _make_supplier_and_item(key="shop_a", product_id="a")
    supplier, _ = _make_supplier_and_item(key="shop_b", product_id="b")

    def column() -> bool:
        page = panel.get(DIRECTORY).content.decode()
        return "کیف پول" in page.split("<thead>", 1)[1].split("</thead>", 1)[0]

    assert not column()
    supplier.wallet_balance_amount, supplier.wallet_balance_currency = Decimal("12.50"), "USD"
    supplier.save()
    assert column()


@pytest.mark.django_db
def test_the_rate_opens_in_the_digits_its_box_is_typed_in(panel: Client) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    for address in (DIRECTORY, OFFERS, WATCH):
        assert 'value="290,000"' in panel.get(address).content.decode(), address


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
    assert drop["price_change"] == "۲۵٪ کمتر"
    # Two currencies do not compare.
    assert other_currency["price_change"] == ""
    assert not sold["price_moved"] and sold["stock_moved"]
    body = page.content.decode()
    assert "از \u2066$8.00\u2069 به \u2066$6.00\u2069" in body


@pytest.mark.django_db
def test_the_changes_have_numbered_pages_that_keep_the_search_and_the_way_back(
    panel: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    supplier, _ = _make_supplier_and_item()
    for number in range(5):
        _change(supplier, f"offer-{number}")
    monkeypatch.setattr(supplier_admin, "PAGE_SIZE", 2)
    asked = {"q": "offer", "kind": "price_drop", "return_to": OFFERS}
    page = panel.get(CHANGES, {**asked, "page": "2"})
    assert len(page.context["changes"]) == 2
    body = page.content.decode()
    pages = body.split('class="list-pages"', 1)[1].split("</nav>", 1)[0]
    assert '<span aria-current="page">۲</span>' in pages
    addresses = [unescape(href) for href in re.findall(r'href="([^"]*)"', pages)]
    for address, number in zip(addresses, ("1", "1", "3", "3"), strict=True):
        assert parse_qs(urlsplit(address).query) == {
            key: [value] for key, value in {**asked, "page": number}.items()
        }
    # The cross in the search box takes off the search alone.
    assert parse_qs(urlsplit(page.context["search_clear_url"]).query) == {
        "kind": ["price_drop"],
        "return_to": [OFFERS],
    }
    nothing = panel.get(CHANGES, {"q": "nobody"}).content.decode()
    assert "تغییری پیدا نکردیم" in nothing and "پاک کردن جستجو و فیلترها" in nothing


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
    assert chips[f"تأمین‌کننده: {supplier.label}"] == f"{CHANGES}?linked=1"
    assert chips["فقط پیشنهادهای متصل به پلن"] == f"{CHANGES}?supplier={supplier.key}"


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
@pytest.mark.parametrize("width", [1440, 1920])
def test_what_is_known_of_a_supplier_takes_one_line_under_its_name(
    open_panel: Callable[..., Page], settings: Any, width: int
) -> None:
    """One fact fell onto a line of its own in most rows, so the list was a stair."""
    settings.SUPPLIER_CONNECTIONS = _connections("shop0", "shop1", "shop2")
    for number, handle in enumerate(("@aa_bot", "@sample_store_bot", "@longer_sample_en_bot")):
        _make_supplier_and_item(key=f"shop{number}", product_id=f"p{number}")
        SupplierSnapshot.objects.filter(key=f"shop{number}").update(
            handle=handle,
            external_id=f"100000000{number}",
            last_diff_summary={
                "price_drops": 302,
                "price_hikes": 83,
                "restocked": 1,
                "out_of_stock": 1,
            },
        )
    # One supplier with the longest button must not take the room of the others.
    SupplierSnapshot.objects.filter(key="shop0").update(
        last_error_code="suspicious_drop", last_error_at=timezone.now()
    )
    page = open_panel(DIRECTORY, width=width)
    lines = page.locator(".supplier-more .offer__facts").evaluate_all(
        "(lists) => lists.map((ul) => new Set([...ul.children].map((li) => li.offsetTop)).size)"
    )
    assert lines == [1, 1, 1]


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [1024, 1440])
def test_a_refresh_leaves_the_columns_of_the_suppliers_where_they_are(
    open_panel: Callable[..., Page], settings: Any, width: int
) -> None:
    """A state or a button with a longer word pushed every column of the list aside."""
    settings.SUPPLIER_CONNECTIONS = _connections("shop0", "shop1")
    for number in range(2):
        _make_supplier_and_item(key=f"shop{number}", product_id=f"p{number}")
    page = open_panel(DIRECTORY, width=width)
    edges = """() => [...document.querySelectorAll('.supply-table--suppliers thead th')]
        .map((head) => Math.round(head.getBoundingClientRect().left))"""
    before = page.evaluate(edges)

    waiting, failed = SupplierSnapshot.objects.order_by("key")
    SupplierRefreshJob.objects.create(supplier=waiting, token="t-1")  # noqa: S106
    failed.last_error_code, failed.last_error_at = "timeout", timezone.now()
    failed.save(update_fields=["last_error_code", "last_error_at"])
    page.reload()
    expect(page.locator("[data-supplier-job-pill]:visible")).to_have_text("در صف دریافت")
    expect(page.get_by_role("button", name="تلاش دوباره", exact=True)).to_be_visible()
    assert page.evaluate(edges) == before


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_the_picture_box_of_a_supplier_is_the_panels_own(open_panel: Callable[..., Page]) -> None:
    """The browser's «Choose File» stood in a Persian form, in the browser's language."""
    page = open_panel(DIRECTORY, width=1440)
    page.locator("#supplier-add").evaluate("(fold) => { fold.open = true; }")
    box, name = page.locator(".file-box"), page.locator("#new-sup-name")
    expect(box.locator(".file-box__name")).to_have_value("فایلی انتخاب نشده")
    assert box.locator('[type="file"]').evaluate("(input) => input.offsetWidth") <= 1
    assert box.evaluate("(own) => own.offsetHeight") == name.evaluate(
        "(field) => field.offsetHeight"
    )
    box.locator('[type="file"]').set_input_files(
        {"name": "logo.png", "mimeType": "image/png", "buffer": b"x"}
    )
    expect(box.locator(".file-box__name")).to_have_value("logo.png")


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("with_wallet", [False, True])
def test_the_last_button_of_a_supplier_stays_inside_its_table(
    open_panel: Callable[..., Page], settings: Any, with_wallet: bool
) -> None:
    """The box cuts what does not fit: a wallet column pushed «تلاش دوباره» over its edge."""
    settings.SUPPLIER_CONNECTIONS = _connections("shop0")
    _make_supplier_and_item(key="shop0", product_id="p0")
    SupplierSnapshot.objects.filter(key="shop0").update(
        handle="@a_long_sample_store_bot",
        last_diff_summary={"price_drops": 12, "out_of_stock": 7},
        last_error_code="suspicious_drop",
        last_error_at=timezone.now(),
        wallet_balance_amount=Decimal("12500.50") if with_wallet else None,
        wallet_balance_currency="USDT" if with_wallet else "",
    )
    page = open_panel(DIRECTORY, width=1440)
    row = page.locator("[data-dir-row]")
    expect(row.get_by_role("link", name="بررسی و تأیید کاهش")).to_be_visible()
    for width in (390, 768, 950, 1024, 1090, 1280, 1366, 1920):
        page.set_viewport_size({"width": width, "height": 900})
        outside = page.locator(".supply-table-box").evaluate("""(box) => {
              const edge = box.getBoundingClientRect();
              return [...box.querySelectorAll('tbody a, tbody button, tbody bdi, tbody li')]
                .filter((part) => part.checkVisibility())
                .map((part) => part.getBoundingClientRect())
                .filter((part) => part.left < edge.left || part.right > edge.right).length;
            }""")
        assert outside == 0, width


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
        rows = page.locator("[data-dir-row]:visible")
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


@pytest.mark.django_db
def test_a_number_on_home_opens_the_plans_it_counts(panel: Client, owner: User) -> None:
    """Both lines led to one list of every unfinished plan, with no word on which was which."""
    supplier_feed.save_shared_usdt_rate(290_000)
    wanted: dict[str, set[int]] = {"misfits": set(), "waiting": set()}
    for idx in range(2):
        for kind, delivery in (
            ("misfits", Product.DeliveryType.ON_CUSTOMER_ACCOUNT),
            ("waiting", Product.DeliveryType.READY_ACCOUNT),
        ):
            plan = _make_plan(slug=f"{kind}-{idx}", delivery_type=delivery)
            _, item = _make_supplier_and_item(key=f"{kind}_{idx}", product_id=f"{kind}-{idx}")
            supplier_watch.add_plan_link(plan.pk, item.pk)
            wanted[kind].add(plan.pk)
    _linked_plan(9, owner)

    home = panel.get(reverse("admin:index")).content.decode()

    for kind, plans in wanted.items():
        url = f"{WATCH}?filter={kind}"
        assert f'href="{url}"' in home
        page = panel.get(url)
        assert {row["plan"].pk for row in page.context["plan_rows"]} == plans
        # The list says what it was narrowed to.
        assert len(page.context["chips"]) == 1, kind


@pytest.mark.django_db
def test_a_loss_without_a_discount_speaks_of_no_discount(owner: User) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    messages = []
    for idx, promo in enumerate((None, 1_500_000)):
        plan = _make_plan(slug=f"loss-{idx}", promo_price=promo)
        _, item = _make_supplier_and_item(key=f"loss_{idx}", product_id=f"loss-{idx}")
        link = supplier_watch.add_plan_link(plan.pk, item.pk)
        supplier_watch.verify_plan_link(link.pk, user=owner)
        link = PlanSupplierLink.objects.select_related("supplier_item__supplier").get(pk=link.pk)
        with pytest.raises(supplier_watch.ApprovalValidationError) as refused:
            supplier_watch.apply_supplier_price_approval(
                token=supplier_watch.build_approval_token(plan, link, usdt_rate_toman=290_000),
                user=owner,
                new_cost_price=Decimal(1_977_800),
                new_sale_price=Decimal(3_800_000) if promo else Decimal(1_800_000),
                promo_action="keep",
            )
        assert refused.value.code == "loss_confirmation_required"
        messages.append(str(refused.value))
    assert "تخفیف" not in messages[0] and "قیمت فروش را بیشتر کنید" in messages[0]
    assert "تخفیف" in messages[1]


def _send_price(
    panel: Client, plan: Plan, based_on: PlanSupplierLink | None = None, **sent: str
) -> Any:
    """The price form as the page prints it, with these boxes written over."""
    page = panel.get(_plan_url(plan), {"ref_link": based_on.pk} if based_on else {})
    form = page.context["price_form"]
    return panel.post(
        page.context["approve_url"],
        {
            "approval_token": page.context["approval_token"],
            "ref_link_id": page.context["chosen_eval"].link.pk,
            "new_cost_price": form["cost"],
            "new_sale_price": form["sale"],
            "promo_action": "keep",
            "promo_shown": form["shown_promo"],
            "new_promo_price": form["promo"],
            **sent,
        },
    )


LOSS_TICK = 'name="confirm_loss"'
SELLS_AT_A_LOSS = "کمتر از قیمت تأمین است و با ضرر می‌فروشم."


@pytest.mark.django_db
def test_a_cost_written_too_low_never_hides_a_loss(panel: Client, owner: User) -> None:
    """One digit short in the cost box saved a losing price without a question, and marked the
    open alert about it as seen."""
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(sale_price=700_000)
    _, item = _make_supplier_and_item()
    supplier_watch.verify_plan_link(supplier_watch.add_plan_link(plan.pk, item.pk).pk, user=owner)
    supplier_feed.save_shared_usdt_rate(110_000)
    alert = SupplierAlert.objects.get(kind=SupplierAlert.Kind.BELOW_COST)

    refused = _send_price(panel, plan, new_cost_price="75020", new_sale_price="720000")
    assert refused.status_code == 400
    assert "قیمت تأمین امروز (۷۵۰,۲۰۰ تومان)" in refused.context["approval_error"]
    body = refused.content.decode()
    # Whoever does buy for less than the estimate loses nothing, so the box does not say so.
    assert LOSS_TICK in body and SELLS_AT_A_LOSS not in body
    assert "کمتر از قیمت تأمین امروز است." in body
    plan.refresh_from_db()
    alert.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (2_000_000, 700_000)
    assert alert.acknowledged_at is None

    # The real cost below the sale price is a loss like any other.
    plain = _send_price(panel, plan, new_sale_price="720000")
    assert plain.status_code == 400 and SELLS_AT_A_LOSS in plain.content.decode()

    meant = _send_price(
        panel, plan, new_cost_price="700000", new_sale_price="720000", confirm_loss="on"
    )
    assert meant.status_code == 302
    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (700_000, 720_000)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("cost", "sale"),
    [("900000", "950000"), ("600000", "700000"), ("682000", "682000")],
    ids=["a cost above the estimate", "a lower cost", "sold at cost"],
)
def test_a_price_that_covers_todays_cost_asks_nothing(
    panel: Client, owner: User, cost: str, sale: str
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _linked_plan(1, owner).plan
    assert LOSS_TICK not in panel.get(_plan_url(plan)).content.decode()
    saved = _send_price(panel, plan, new_cost_price=cost, new_sale_price=sale)
    assert saved.status_code == 302
    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (int(cost), int(sale))


@pytest.mark.django_db
def test_a_discount_that_starts_later_is_weighed_against_the_cost_too(
    panel: Client, owner: User
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _linked_plan(1, owner).plan
    plan.promo_price = Decimal(3_000_000)
    plan.promo_starts_at = timezone.now() + timedelta(hours=1)
    plan.promo_ends_at = timezone.now() + timedelta(days=2)
    plan.save()

    # Under the supplier's price of today, then under a higher cost that was written.
    for cost, promo, said in (("682000", "600000", "۶۸۲,۰۰۰"), ("900000", "800000", "۹۰۰,۰۰۰")):
        sent = {"new_cost_price": cost, "promo_action": "update", "new_promo_price": promo}
        refused = _send_price(panel, plan, **sent)
        assert refused.status_code == 400
        assert (
            f"تخفیف زمان‌بندی‌شده کمتر از قیمت تأمین ({said} تومان)"
            in refused.context["approval_error"]
        )
        assert LOSS_TICK in refused.content.decode()
        plan.refresh_from_db()
        assert plan.promo_price == 3_000_000

    covered = {"promo_action": "update", "new_promo_price": "700000"}
    assert _send_price(panel, plan, **covered).status_code == 302
    meant = {"promo_action": "update", "new_promo_price": "600000", "confirm_loss": "on"}
    assert _send_price(panel, plan, **meant).status_code == 302
    plan.refresh_from_db()
    assert plan.promo_price == 600_000


def _supplied_by(plan: Plan, owner: User, **usd: str) -> dict[str, PlanSupplierLink]:
    """The plan with these confirmed suppliers, the main one first."""
    links = {}
    for key, price in usd.items():
        _, item = _make_supplier_and_item(key=key, product_id=key, price=price, usd_price=price)
        link = supplier_watch.add_plan_link(plan.pk, item.pk)
        supplier_watch.verify_plan_link(link.pk, user=owner)
        links[key] = link
    return links


def _an_hour_old(link: PlanSupplierLink) -> None:
    """Up to date on every page, too old for a price."""
    SupplierSnapshot.objects.filter(pk=link.supplier_item.supplier_id).update(
        fetched_at=timezone.now() - timedelta(minutes=60)
    )


def _out_of_stock(link: PlanSupplierLink) -> None:
    SupplierItem.objects.filter(pk=link.supplier_item_id).update(
        stock_status="out_of_stock", available=0
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("usd", "main_is", "watch_enabled", "counted", "cost"),
    [
        ({"main": "10", "spare": "8"}, _an_hour_old, False, "main", "۱,۰۰۰,۰۰۰"),
        ({"main": "10", "first": "12", "spare": "8"}, _out_of_stock, False, "first", "۱,۲۰۰,۰۰۰"),
        ({"main": "7", "first": "12", "spare": "8"}, _an_hour_old, True, "first", "۱,۲۰۰,۰۰۰"),
    ],
    ids=[
        "the page counts with the main supplier",
        "the page counts with another backup",
        "only the alerts count with another backup",
    ],
)
def test_a_cheaper_backup_in_the_form_never_hides_a_loss(
    panel: Client,
    owner: User,
    usd: dict[str, str],
    main_is: Callable[[PlanSupplierLink], None],
    watch_enabled: bool,
    counted: str,
    cost: str,
) -> None:
    """The form as the page printed it saved a losing price without a question, and marked the
    open alert about it as seen: it weighed the price against its own supplier alone."""
    supplier_feed.save_shared_usdt_rate(70_000)
    SupplierSettings.objects.update(watch_enabled=watch_enabled)
    plan = _make_plan(sale_price=950_000)
    links = _supplied_by(plan, owner, **usd)
    main_is(links["main"])
    supplier_feed.save_shared_usdt_rate(100_000)
    alert = SupplierAlert.objects.get(kind=SupplierAlert.Kind.BELOW_COST)

    # Whoever buys from the backup may lose nothing, so the box to tick does not say so.
    form = panel.get(_plan_url(plan), {"ref_link": links["spare"].pk})
    assert form.context["price_form"]["cost"] == "800000"
    assert SELLS_AT_A_LOSS not in form.content.decode()
    refused = _send_price(panel, plan, links["spare"])
    assert refused.status_code == 400
    error = refused.context["approval_error"]
    assert f"قیمت تأمین امروز (\u2068Supplier {counted}\u2069، {cost} تومان)" in error
    # The cost in the box is right, so nothing asks to look at it again.
    assert "قیمت تأمینی را که نوشته‌اید" not in error
    body = refused.content.decode()
    assert LOSS_TICK in body and SELLS_AT_A_LOSS not in body
    plan.refresh_from_db()
    alert.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (2_000_000, 950_000)
    assert alert.acknowledged_at is None

    assert _send_price(panel, plan, links["spare"], confirm_loss="on").status_code == 302
    covered = _send_price(panel, plan, links["spare"], new_sale_price="1200000")
    assert covered.status_code == 302
    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (800_000, 1_200_000)


@pytest.mark.django_db
def test_a_later_discount_on_a_backups_form_names_the_supplier_it_loses_with(
    panel: Client, owner: User
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(
        promo_price=3_000_000,
        promo_starts_at=timezone.now() + timedelta(hours=1),
        promo_ends_at=timezone.now() + timedelta(days=2),
    )
    _an_hour_old(_supplied_by(plan, owner, main="10", spare="8")["main"])
    for cost, promo, said in (
        ("800000", "900000", "(\u2068Supplier main\u2069، ۱,۰۰۰,۰۰۰ تومان)"),
        ("1100000", "1050000", "(۱,۱۰۰,۰۰۰ تومان)"),
    ):
        sent = {"new_cost_price": cost, "promo_action": "update", "new_promo_price": promo}
        refused = _send_price(panel, plan, **sent)
        assert refused.status_code == 400
        assert f"تخفیف زمان‌بندی‌شده کمتر از قیمت تأمین {said}" in refused.context["approval_error"]


@pytest.mark.django_db
def test_a_cost_or_a_profit_of_nothing_is_a_figure(panel: Client, owner: User) -> None:
    """A plan whose cost was never written down read «قیمت تأمین: رایگان»."""
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(cost_price=0, sale_price=682_000)
    bare = panel.get(_plan_url(plan))
    assert bare.context["cost_display"] == "۰ تومان"
    _, item = _make_supplier_and_item()
    supplier_watch.verify_plan_link(supplier_watch.add_plan_link(plan.pk, item.pk).pk, user=owner)
    page = panel.get(_plan_url(plan))
    assert page.context["recorded_cost_display"] == page.context["margin_display"] == "۰ تومان"
    offer = panel.get(
        reverse("admin:catalog_product_supplier_offer", kwargs={"item_id": item.pk})
    ).content.decode()
    assert "سود ۰ تومان" in offer

    assert _send_price(panel, plan, new_sale_price="900000").status_code == 302
    history = panel.get(_plan_url(plan)).content.decode()
    assert "قیمت تأمین از ۰ تومان به ۶۸۲,۰۰۰ تومان" in history
    assert "برآورد: ۶۸۲,۰۰۰ تومان" in history and "تخمین" not in history
    for html in (bare.content.decode(), page.content.decode(), offer, history):
        assert "رایگان" not in html


@pytest.mark.django_db
def test_a_removed_offer_never_reads_as_in_stock(panel: Client, owner: User) -> None:
    link = _linked_plan(1, owner)
    stock = re.compile(r"<dt>موجودی</dt>\s*<dd>۱۰</dd>")
    assert stock.search(panel.get(_plan_url(link.plan)).content.decode())
    # The feed leaves the last stock on an offer that left the list.
    SupplierItem.objects.filter(pk=link.supplier_item_id).update(
        is_active=False, removed_at=timezone.now()
    )
    body = panel.get(_plan_url(link.plan)).content.decode()
    assert "حذف‌شده از تأمین‌کننده" in body and not stock.search(body)
