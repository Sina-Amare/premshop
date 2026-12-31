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
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from playwright.sync_api import Browser, Page, expect

from apps.accounts.models import User
from apps.catalog import supplier_admin, supplier_feed, supplier_watch, supplier_watch_admin
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    Product,
    SupplierAlert,
    SupplierItem,
    SupplierItemChange,
    SupplierRefreshJob,
    SupplierSnapshot,
)
from apps.catalog.tests.test_admin_browser import (
    browser_cookies,
    finish,
    hold_posts,
    middle,
    press,
)
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_supplier_watch import _make_plan, _make_supplier_and_item
from apps.catalog.tests.test_supplier_worker import _configure_primary
from apps.core.panel_links import with_return_to
from apps.orders.models import OrderItem, OrderItemEvent
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.conftest import encryption_keys as encryption_keys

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


def _linked_plan(idx: int, owner: User, *, waits: bool = False) -> PlanSupplierLink:
    """A plan with one supplier, on sale from it or still waiting for a word about a difference."""
    plan = _make_plan(slug=f"linked-{idx}")
    needs = {"customer_email": True} if waits else None
    _, item = _make_supplier_and_item(
        key=f"linked_{idx}", product_id=f"linked-offer-{idx}", purchase_requirements=needs
    )
    return supplier_watch.add_plan_link(plan.pk, item.pk, user=owner)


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
    supplier_feed.save_shared_usdt_rate(290_000)
    empty = panel.get(WATCH)
    assert empty.context["tab_key"] == "all"
    assert "هنوز هیچ پلنی تأمین‌کننده ندارد" in empty.content.decode()
    _linked_plan(1, owner)
    assert panel.get(WATCH).context["tab_key"] == "all"
    _make_plan(slug="waiting")
    assert panel.get(WATCH).context["tab_key"] == "missing"
    _linked_plan(2, owner, waits=True)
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
    supplier_watch.add_plan_link(losing.pk, item.pk, user=owner)

    page = panel.get(WATCH, {"filter": "all"})
    rows = {row["plan"].pk: row for row in page.context["plan_rows"]}
    # The plan with something to do is read first.
    assert next(iter(rows)) == losing.pk
    assert rows[losing.pk]["margin_is_loss"] and rows[losing.pk]["margin_percent_display"] == "۱۷٪"
    assert rows[losing.pk]["cost_quote"] == "$7.00"
    assert rows[losing.pk]["state_label"] == str(supplier_watch.FOR_LOSS.label)
    # Why the sale stopped is said once, by the state.
    assert not rows[losing.pk]["issues"]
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
        _linked_plan(idx, owner, waits=idx % 2 == 1)
        _make_plan(slug=f"free-{idx}")
    before = {
        tab: _queries(panel, f"{WATCH}?filter={tab}") for tab in ("all", "attention", "missing")
    }
    for idx in range(3, 18):
        _linked_plan(idx, owner, waits=idx % 2 == 1)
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
def test_all_alerts_are_put_away_at_once_but_never_one_nobody_has_seen(
    panel: Client, owner: User
) -> None:
    link = _linked_plan(1, owner)

    def raised(number: int) -> SupplierAlert:
        return SupplierAlert.objects.create(
            dedupe_key=f"alert-{number}",
            kind=SupplierAlert.Kind.PRICE_HIKE,
            plan=link.plan,
            supplier=link.supplier_item.supplier,
            title=f"افزایش قیمت {number}",
            status=SupplierAlert.Status.SKIPPED,
        )

    raised(0)
    button = "همه بررسی شد"
    # One alone has its own button.
    assert button not in panel.get(WATCH).content.decode()
    for number in range(1, 45):
        raised(number)
    page = panel.get(WATCH, {"filter": "all"})
    assert button in page.content.decode()
    assert button not in panel.get(WATCH, {"alerts": "all"}).content.decode()
    meanwhile = raised(45)
    sent = {"up_to": page.context["newest_alert"], "next": page.context["alerts_list_url"]}
    url = reverse("admin:catalog_product_supplier_watch_alerts_ack")
    assert panel.post(url, sent)["Location"] == f"{WATCH}?filter=all"
    assert list(SupplierAlert.objects.filter(acknowledged_at=None)) == [meanwhile]
    for wrong in ("", "x", "9" * 30):
        assert panel.post(url, {"up_to": wrong}).status_code == 302
    assert SupplierAlert.objects.filter(acknowledged_at=None).count() == 1
    assert panel.get(url).status_code == 405


@pytest.mark.django_db
def test_an_alert_is_sent_again_only_where_telegram_can_take_it(
    panel: Client, owner: User, settings: Any
) -> None:
    link = _linked_plan(1, owner)
    SupplierAlert.objects.create(
        dedupe_key="a",
        kind=SupplierAlert.Kind.PRICE_HIKE,
        plan=link.plan,
        supplier=link.supplier_item.supplier,
        title="افزایش قیمت",
        status=SupplierAlert.Status.SKIPPED,
    )
    settings.TELEGRAM_BOT_TOKEN, settings.OPERATOR_TELEGRAM_CHAT_ID = "", None
    assert "ارسال دوباره به تلگرام" not in panel.get(WATCH).content.decode()
    settings.TELEGRAM_BOT_TOKEN, settings.OPERATOR_TELEGRAM_CHAT_ID = "1:made-up", 5
    assert "ارسال دوباره به تلگرام" in panel.get(WATCH).content.decode()


@pytest.mark.django_db
def test_the_check_has_no_switch_and_says_what_it_does_by_itself(panel: Client) -> None:
    url = panel.get(WATCH).context["watch_settings_url"]
    boxes = {
        "watch_interval_minutes": "20",
        "price_alert_threshold_percent": "4",
        "price_drop_alert_threshold_percent": "6",
    }
    # A page left open from before still sends the old switch.
    before = supplier_watch.get_watch_settings().watch_enabled
    panel.post(url, {"watch_action": "pause", "watch_enabled": "", **boxes})
    saved = supplier_watch.get_watch_settings()
    assert (saved.watch_enabled, saved.watch_interval_minutes) == (before, 20)
    assert saved.price_alert_threshold_percent == 4
    assert saved.price_drop_alert_threshold_percent == 6

    body = panel.get(WATCH).content.decode()
    settings_form = body.split('id="watch-settings"', 1)[1].split("</form>", 1)[0]
    assert "watch_enabled" not in body and "watch_action" not in body
    assert "قیمت و موجودی تأمین‌کننده‌های متصل مرتب بررسی می‌شود" in settings_form
    assert "مگر برای پلنی که حداقل سود دارد" in settings_form
    for word in ("خاموش", "روشن", "بدون تأیید شما"):
        assert word not in settings_form


@pytest.mark.django_db
def test_a_refused_check_setting_keeps_what_was_typed_beside_its_reason(panel: Client) -> None:
    here = f"{WATCH}?filter=all&q=chatgpt"
    url = panel.get(here).context["watch_settings_url"]
    answer = panel.post(
        url,
        {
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
    assert interval == "برای «فاصله‌ی بررسی‌ها (دقیقه)» عددی از ۵ تا ۱۲۰ وارد کنید."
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
def test_a_plan_without_a_supplier_leads_to_the_offers_and_can_be_priced(panel: Client) -> None:
    plan = _make_plan(status=Product.Status.DRAFT)
    page = panel.get(_plan_url(plan))
    (step,) = page.context["decisions"]
    assert step["href"] == with_return_to(f"{OFFERS}?plan={plan.pk}", _plan_url(plan))
    assert step["label"] == "انتخاب تأمین‌کننده"
    assert str(page.context["supply_label"]) == "بدون تأمین‌کننده"
    body = page.content.decode()
    # Its one task stands first, where the suppliers will be.
    work = body.split('id="watch-plan-title"', 1)[1]
    headings = re.findall(r'<h2 id="([^"]+)"', work)
    assert headings == ["watch-chain-heading", "plan-hand-heading", "watch-approval-heading"]
    assert work.index("watch-chain-heading") < work.index(step["text"])
    assert 'id="plan-suppliers"' in work

    # The cost its price is weighed against is the one typed in the plan's form.
    refused = _send_price(panel, plan, new_sale_price="1900000")
    assert refused.status_code == 400
    assert "هر فروش ۱۰۰,۰۰۰ تومان ضرر دارد" in refused.content.decode()
    saved = _send_price(panel, plan, follow=True, new_sale_price="2500000")
    (message,) = saved.context["messages"]
    assert "ذخیره شد. این پلن تأمین‌کننده ندارد." in str(message)
    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (2_000_000, 2_500_000)


@pytest.mark.django_db
def test_a_plan_review_lists_its_decisions_before_its_suppliers_and_prices(
    panel: Client, owner: User
) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(sale_price=600_000)
    links = _offers(
        plan, main={"usd": "7"}, spare={"purchase_requirements": {"customer_email": True}}
    )
    supplier_watch.set_primary_link(links["main"].pk)

    page = panel.get(_plan_url(plan))
    steps = page.context["decisions"]
    assert [step["href"] for step in steps] == [
        f"#link-{links['spare'].pk}",
        "#watch-approval-heading",
    ]
    assert SPARE in steps[0]["text"]
    assert "۱۰۰,۰۰۰ تومان" in steps[1]["text"] and steps[1]["tone"] == "problem"
    body = page.content.decode()
    order = [
        body.index(f'id="{part}"')
        for part in (
            "watch-plan-title",
            "watch-decisions-heading",
            "watch-chain-heading",
            "watch-approval-heading",
        )
    ]
    assert order == sorted(order)
    for action in ("verify", "primary", "move", "remove"):
        assert page.context["link_cards"][1][f"{action}_url"]


@pytest.mark.django_db
def test_a_plan_review_keeps_the_way_back_through_its_actions(panel: Client, owner: User) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _linked_plan(1, owner, waits=True).plan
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
            "price_token": after.context["price_token"],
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
    # The price is now the newest line of the history.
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
        "price_token": page.context["price_token"],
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
            "price_token": page.context["price_token"],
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
def test_an_offer_that_can_never_fit_asks_for_another_one(panel: Client) -> None:
    plan = _scene("misfit")
    page = panel.get(_plan_url(plan))
    (step,) = page.context["decisions"]
    (card,) = page.context["link_cards"]
    assert step["label"] == "انتخاب پیشنهاد دیگر" and step["tone"] == "problem"
    assert step["href"].startswith(f"{OFFERS}?plan={plan.pk}&")
    assert card["blockers"] and not card["differences"]
    body = page.content.decode()
    # Told on its card, and nothing there offers a confirmation that would be refused.
    assert card["blockers"][0] in body and card["verify_url"] not in body

    # Home counts it as what it is, and not among those that wait for a yes.
    jobs = {job.key: job for job in panel.get(reverse("admin:index")).context["work"]["jobs"]}
    assert jobs["misfits"].count == 1 and jobs["misfits"].url == _plan_url(plan)
    assert "waiting" not in jobs


@pytest.mark.django_db
def test_a_confirmation_ends_the_wait_and_the_page_says_what_came_of_it(panel: Client) -> None:
    plan = _scene("waiting")
    page = panel.get(_plan_url(plan))
    (card,) = page.context["link_cards"]
    # What differs, the comparison and the button are in sight without a press.
    body = page.content.decode()
    assert card["differences"][0] in body and "تأیید با همین تفاوت" in body
    assert re.search(r'<details class="[^"]*link-card__compare" open>', body)

    stale = panel.post(
        card["verify_url"],
        {"expected_offer_fingerprint": "seen-before-it-changed"},
        follow=True,
    )
    (refused,) = stale.context["messages"]
    assert refused.level_tag == "error" and "می‌خرید" not in str(refused)
    assert stale.context["decisions"]

    confirmed = panel.post(
        card["verify_url"],
        {
            "expected_offer_fingerprint": card["eval"].current_offer_fingerprint,
            "expected_promise_fingerprint": card["eval"].current_promise_fingerprint,
        },
        follow=True,
    )
    (message,) = confirmed.context["messages"]
    assert (message.level_tag, str(message)) == (
        "success",
        f"پیشنهاد برای این پلن تأیید شد. {FROM_MAIN}",
    )
    assert not confirmed.context["decisions"]
    body = confirmed.content.decode()
    assert "تأیید با همین تفاوت" not in body
    assert not re.search(r'<details class="[^"]*link-card__compare" open>', body)


@pytest.mark.django_db
def test_a_changed_description_is_told_on_its_card_and_asks_for_nothing(panel: Client) -> None:
    plan = _scene("alone")
    SupplierItem.objects.update(description="Another text of the supplier.")
    page = panel.get(_plan_url(plan))
    (card,) = page.context["link_cards"]
    assert card["state"].key == "drifted" and card["is_in_use"]
    assert not page.context["decisions"]
    body = page.content.decode()
    assert "متن جدید را دیدم" in body and "تأیید با همین تفاوت" not in body
    listed = panel.get(WATCH, {"filter": "all"})
    assert not listed.context["plan_rows"][0]["needs_attention"]
    assert listed.context["attention_count"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("typed", "told"),
    [
        ("300000", "نرخ تتر از ۲۹۰,۰۰۰ تومان به ۳۰۰,۰۰۰ تومان تغییر کرد."),
        ("290000", "نرخ تتر ۲۹۰,۰۰۰ تومان ذخیره شد."),
    ],
)
def test_a_new_rate_is_told_beside_the_old_one(panel: Client, typed: str, told: str) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    page = panel.post(RATE, {"usdt_rate": typed, "next": WATCH}, follow=True)
    (message,) = page.context["messages"]
    assert message.level_tag == "success" and str(message).startswith(told)


@pytest.mark.django_db
def test_a_rate_far_from_the_last_one_is_asked_about_before_it_moves_a_cost(
    panel: Client, owner: User
) -> None:
    supplier_feed.save_shared_usdt_rate(290_000)
    plan = _linked_plan(1, owner).plan
    cost = Plan.objects.get(pk=plan.pk).cost_price
    for address in (WATCH, _plan_url(plan), OFFERS, DIRECTORY):
        page = panel.post(RATE, {"usdt_rate": "29000", "next": address}, follow=True)
        assert supplier_feed.get_shared_usdt_rate() == 290_000, address
        assert not list(page.context["messages"])
        body = page.content.decode()
        assert "با نرخ قبلی (۲۹۰,۰۰۰ تومان) فرق دارد و هنوز ذخیره نشده است" in body
        assert 'name="confirmed_usdt_rate" value="29000"' in body
    # The word was given for one number: another slip is asked about again.
    data = {"usdt_rate": "2900", "confirmed_usdt_rate": "29000", "next": WATCH}
    panel.post(RATE, data, follow=True)
    assert supplier_feed.get_shared_usdt_rate() == 290_000
    assert Plan.objects.get(pk=plan.pk).cost_price == cost
    data = {"usdt_rate": "۲۹,۰۰۰", "confirmed_usdt_rate": "29000", "next": WATCH}
    page = panel.post(RATE, data, follow=True)
    (message,) = page.context["messages"]
    assert str(message) == "نرخ تتر از ۲۹۰,۰۰۰ تومان به ۲۹,۰۰۰ تومان تغییر کرد."
    assert supplier_feed.get_shared_usdt_rate() == 29_000
    assert "confirmed_" not in panel.get(WATCH).content.decode()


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
    assert supplier.label in str(message) and "در صف به‌روزرسانی است" in str(message)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("read", "failed", "level", "told"),
    [
        (3, 0, "success", "به‌روزرسانی تمام شد. ۳ فهرست به‌روز شد."),
        (
            2,
            1,
            "warning",
            "به‌روزرسانی تمام شد. ۲ فهرست به‌روز شد و ۱ فهرست به‌روز نشد.",
        ),
        (0, 3, "error", "به‌روزرسانی تمام شد، ولی ۳ فهرست به‌روز نشد."),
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
        assert progress(page) == "در حال به‌روزرسانی، ۰ از ۱ انجام شد"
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
    in_the_queue = (
        "به‌روزرسانی تأمین‌کننده‌ها فعلاً کار نمی‌کند."
        f" وقتی راه بیفتد، فهرست {label} هم به‌روز می‌شود."
    )
    # Each press with what it is answered while nothing carries it out.
    for address, data, still_waiting, waits in (
        (refresh_all, {}, False, "فهرست ۱ تأمین‌کننده در صف به‌روزرسانی است."),
        (refresh_all, {}, True, "۱ فهرست از قبل در صف به‌روزرسانی است."),
        (
            reverse("admin:catalog_product_supplier_retry_failed"),
            {},
            False,
            "فهرست ۱ تأمین‌کننده دوباره در صف به‌روزرسانی است.",
        ),
        (
            reverse("admin:catalog_product_supplier_refresh_one", args=[supplier.key]),
            {},
            False,
            in_the_queue,
        ),
        (own_page, {"action": "refresh"}, False, "فهرست در صف به‌روزرسانی است."),
        (own_page, {"action": "refresh"}, True, "این فهرست از قبل در صف به‌روزرسانی است."),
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
def test_one_problem_is_told_once_with_one_button(panel: Client, settings: Any) -> None:
    plan = _scene("silent")
    settings.SUPPLIER_CONNECTIONS = _connections("main")
    SupplierSnapshot.objects.update(last_error_code="timeout")
    page = panel.get(_plan_url(plan))
    (step,), (card,) = page.context["decisions"], page.context["link_cards"]
    reason = "بیش از شش ساعت است جواب نمی‌دهد"
    assert step["text"].startswith(f"{MAIN} {reason}")
    assert not (card["blockers"] or card["differences"])
    body = page.content.decode()
    assert body.count(reason) == 1
    assert step["action"] == card["refresh_url"]
    assert body.count(f'action="{card["refresh_url"]}"') == 1
    # The last figures are known, and the task says that they are the last ones.
    assert page.context["margin_display"] == "۵۰۰,۰۰۰ تومان"
    assert "از آخرین به‌روزرسانی مانده است" in step["text"]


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
    expect(page.locator("[data-supplier-job-pill]:visible")).to_have_text("در صف")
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
    expect(row.get_by_role("link", name="بررسی و تأیید فهرست جدید")).to_be_visible()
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
    """Every line led to one list of every unfinished plan, with no word on which was which."""
    supplier_feed.save_shared_usdt_rate(290_000)
    offers: dict[str, dict[str, Any]] = {
        "misfits": {"min_quantity": 5},
        "waiting": {"purchase_requirements": {"customer_email": True}},
        "stopped": {"stock_status": "out_of_stock", "available": 0},
    }
    wanted: dict[str, set[int]] = {kind: set() for kind in offers}
    for idx in range(2):
        for kind, offer in offers.items():
            plan = _make_plan(slug=f"{kind}-{idx}")
            _offers(plan, **{f"{kind}_{idx}": dict(offer)})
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
def test_a_loss_without_a_discount_speaks_of_no_discount(panel: Client) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    told = []
    for idx, promo in enumerate((None, 900_000)):
        plan = _make_plan(slug=f"loss-{idx}", sale_price=1_500_000, promo_price=promo)
        _offers(plan, **{f"loss_{idx}": {}})
        refused = _send_price(panel, plan, new_sale_price="1400000" if promo else "950000")
        assert refused.status_code == 400
        told.append(refused.context["approval_error"])
    assert "تخفیف" not in told[0] and "قیمت فروش را بیشتر کنید" in told[0]
    assert "تخفیف" in told[1]


def _send_price(panel: Client, plan: Plan, *, follow: bool = False, **sent: str) -> Any:
    """The price form as the page prints it, with these boxes written over."""
    page = panel.get(_plan_url(plan))
    form = page.context["price_form"]
    return panel.post(
        page.context["approve_url"],
        {
            "price_token": page.context["price_token"],
            "new_sale_price": form["sale"],
            "promo_action": "keep",
            "promo_shown": form["shown_promo"],
            "new_promo_price": form["promo"],
            **sent,
        },
        follow=follow,
    )


LOSS_TICK = 'name="confirm_loss"'


@pytest.mark.django_db
def test_a_price_under_the_cost_is_asked_once_with_its_loss(panel: Client) -> None:
    plan = _scene("alone")
    page = panel.get(_plan_url(plan)).content.decode()
    # The cost is text beside the boxes the operator fills in.
    form = page.split('class="watch-approval-form"', 1)[1].split("</form>", 1)[0]
    assert "<strong>۱,۰۰۰,۰۰۰ تومان</strong>" in form
    assert re.findall(r'<input[^>]* name="(new_[a-z_]+)"', form) == [
        "new_sale_price",
        "new_min_profit",
    ]
    assert LOSS_TICK not in form

    refused = _send_price(panel, plan, new_sale_price="900000")
    assert refused.status_code == 400
    assert "کمتر از قیمت تأمین (۱,۰۰۰,۰۰۰ تومان)" in refused.context["approval_error"]
    body = refused.content.decode()
    assert LOSS_TICK in body
    assert "با قیمت ۹۰۰,۰۰۰ تومان هر فروش ۱۰۰,۰۰۰ تومان ضرر دارد" in body
    plan.refresh_from_db()
    assert plan.sale_price == 1_500_000

    # The tick speaks of the price beside it, so a lower one is asked about again.
    agreed = re.search(rf'{LOSS_TICK} value="(\d+)"', body)[1]
    slip = _send_price(panel, plan, new_sale_price="90000", confirm_loss=agreed)
    assert slip.status_code == 400 and f'{LOSS_TICK} value="90000">' in slip.content.decode()
    meant = _send_price(panel, plan, follow=True, new_sale_price="900000", confirm_loss=agreed)
    (message,) = meant.context["messages"]
    assert message.level_tag == "warning"
    assert str(message).endswith("و هر فروش ۱۰۰,۰۰۰ تومان ضرر دارد.")
    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (1_000_000, 900_000)
    # The loss holds up to this cost, and nothing is left to do about it.
    assert "از ۱,۰۰۰,۰۰۰ تومان بیشتر شود، فروش متوقف می‌شود" in meant.context["lead"]
    assert not meant.context["decisions"]
    history = " ".join(meant.context["history"][0]["lines"])
    assert "قیمت فروش از ۱,۵۰۰,۰۰۰ تومان به ۹۰۰,۰۰۰ تومان" in history
    assert "قیمت تأمین در همان لحظه: ۱,۰۰۰,۰۰۰ تومان" in history


@pytest.mark.django_db
@pytest.mark.parametrize("sale", ["1200000", "1000000"], ids=["with a profit", "sold at cost"])
def test_a_price_that_covers_the_cost_asks_nothing(panel: Client, sale: str) -> None:
    plan = _scene("alone")
    saved = _send_price(panel, plan, follow=True, new_sale_price=sale)
    (message,) = saved.context["messages"]
    assert message.level_tag == "success" and MAIN in str(message)
    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (1_000_000, int(sale))
    assert LOSS_TICK not in saved.content.decode()


@pytest.mark.django_db
def test_a_higher_price_starts_a_sale_that_a_loss_had_stopped(panel: Client) -> None:
    plan = _scene("loss")
    assert LOSS_TICK in panel.get(_plan_url(plan)).content.decode()
    saved = _send_price(panel, plan, follow=True, new_sale_price="2000000")
    (message,) = saved.context["messages"]
    assert message.level_tag == "success" and "هر فروش ۴۰۰,۰۰۰ تومان سود دارد" in str(message)
    assert saved.context["link_cards"][0]["is_in_use"]
    plan.refresh_from_db()
    assert plan.is_in_stock


@pytest.mark.django_db
def test_a_price_form_older_than_the_cost_is_refused_and_shows_the_new_one(panel: Client) -> None:
    plan = _scene("alone")
    page = panel.get(_plan_url(plan))
    sent = {"price_token": page.context["price_token"], "new_sale_price": "1050000"}
    supplier_feed.save_shared_usdt_rate(110_000)
    supplier_watch.settle_after_edit(plan.product_id)
    refused = panel.post(page.context["approve_url"], sent)
    assert refused.status_code == 400
    assert "در همین فاصله عوض شده است" in refused.context["approval_error"]
    body = refused.content.decode()
    # The new cost, what was typed, and the loss that would be.
    assert refused.context["cost_display"] == "۱,۱۰۰,۰۰۰ تومان"
    assert 'value="1050000"' in body and "هر فروش ۵۰,۰۰۰ تومان ضرر دارد" in body
    plan.refresh_from_db()
    assert plan.sale_price == 1_500_000


@pytest.mark.django_db
def test_a_discount_that_starts_later_is_weighed_against_the_cost_too(panel: Client) -> None:
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(
        sale_price=1_500_000,
        promo_price=1_200_000,
        promo_starts_at=timezone.now() + timedelta(hours=1),
        promo_ends_at=timezone.now() + timedelta(days=2),
    )
    _offers(plan, main={})

    losing = {"promo_action": "update", "new_promo_price": "900000"}
    refused = _send_price(panel, plan, **losing)
    assert refused.status_code == 400
    assert "هنوز شروع نشده، ولی قیمت تخفیفی از قیمت تأمین (۱,۰۰۰,۰۰۰ تومان) کمتر است." in (
        refused.context["approval_error"]
    )
    assert "با قیمت ۹۰۰,۰۰۰ تومان هر فروش ۱۰۰,۰۰۰ تومان ضرر دارد" in refused.content.decode()
    plan.refresh_from_db()
    assert plan.promo_price == 1_200_000

    covered = {"promo_action": "update", "new_promo_price": "1100000"}
    assert _send_price(panel, plan, **covered).status_code == 302
    assert _send_price(panel, plan, **losing, confirm_loss="900000").status_code == 302
    plan.refresh_from_db()
    assert plan.promo_price == 900_000
    # Without the discount nothing is lost any more, so nothing is asked.
    assert _send_price(panel, plan, promo_action="clear").status_code == 302
    plan.refresh_from_db()
    assert plan.promo_price is None
    assert LOSS_TICK not in panel.get(_plan_url(plan)).content.decode()


@pytest.mark.django_db
def test_a_price_is_weighed_against_the_supplier_in_use_and_not_the_main_one(panel: Client) -> None:
    """The main one is cheaper and has run out: its cost would hide what a sale loses now."""
    plan = _scene("backup")
    refused = _send_price(panel, plan, new_sale_price="1100000")
    assert refused.status_code == 400
    assert "(۱,۲۰۰,۰۰۰ تومان)" in refused.context["approval_error"]
    assert "هر فروش ۱۰۰,۰۰۰ تومان ضرر دارد" in refused.content.decode()


@pytest.mark.django_db
def test_a_cost_or_a_profit_of_nothing_is_a_figure(panel: Client) -> None:
    """A plan whose cost was never written down read «قیمت تأمین: رایگان»."""
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(cost_price=0, sale_price=682_000)
    bare = panel.get(_plan_url(plan))
    assert bare.context["cost_display"] == "۰ تومان"
    link = _offers(plan, main={"usd": "6.82"})["main"]
    page = panel.get(_plan_url(plan))
    assert page.context["margin_display"] == "۰ تومان" and not page.context["margin_is_loss"]
    offer = panel.get(
        reverse("admin:catalog_product_supplier_offer", kwargs={"item_id": link.supplier_item_id})
    )
    text, tone = supplier_watch_admin.outcome(plan.pk)
    assert tone == "done" and "۰ تومان سود" in text
    for html in (bare.content.decode(), page.content.decode(), offer.content.decode(), text):
        assert "رایگان" not in html


@pytest.mark.django_db
def test_a_removed_offer_never_reads_as_in_stock(panel: Client, owner: User) -> None:
    link = _linked_plan(1, owner)
    stock = re.compile(r"<dt>موجودی</dt>\s*<dd>۱۰ عدد</dd>")
    assert stock.search(panel.get(_plan_url(link.plan)).content.decode())
    # The feed leaves the last stock on an offer that left the list.
    SupplierItem.objects.filter(pk=link.supplier_item_id).update(
        is_active=False, removed_at=timezone.now()
    )
    body = panel.get(_plan_url(link.plan)).content.decode()
    assert "حذف‌شده از فهرست" in body and not stock.search(body)


# How a plan is supplied now, in one line


def _offers(plan: Plan, **suppliers: dict[str, Any]) -> dict[str, PlanSupplierLink]:
    """The plan with these suppliers in this order, linked the way the panel links them."""
    links = {}
    for key, values in suppliers.items():
        usd = values.pop("usd", "10")
        given = {"key": key, "product_id": key, "price": usd, "usd_price": usd} | values
        _, item = _make_supplier_and_item(**given)
        links[key] = supplier_watch.add_plan_link(plan.pk, item.pk)
    return links


def _scene(state: str) -> Plan:
    """A plan in one of the states its suppliers can put it in, sold for 1,500,000."""
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(cost_price=1_200_000, sale_price=1_500_000, slug=state)
    out: dict[str, Any] = {"stock_status": "out_of_stock", "available": 0}
    if state == "main":
        _offers(plan, main={}, spare={"usd": "12"})
    elif state == "alone":
        _offers(plan, main={})
    elif state == "backup":
        _offers(plan, main=out, spare={"usd": "12"})
    elif state == "main too dear":
        _offers(plan, main={"usd": "16"}, spare={"usd": "12"})
    elif state == "nobody":
        _offers(plan, main=dict(out), spare=dict(out))
    elif state == "loss":
        _offers(plan, main={"usd": "16"}, spare=out)
    elif state == "waiting":
        _offers(plan, main={"purchase_requirements": {"customer_email": True}})
    elif state == "misfit":
        _offers(plan, main={"min_quantity": 5})
    elif state == "removed":
        link = _offers(plan, main={})["main"]
        SupplierItem.objects.filter(pk=link.supplier_item_id).update(is_active=False)
        supplier_watch.evaluate_periodic_watch_conditions()
    elif state == "unknown":
        _offers(plan, main={"stock_status": "unknown", "available": None})
    elif state == "silent":
        _offers(plan, main={"fetched_at": timezone.now() - timedelta(hours=7)})
    elif state == "no rate":
        _offers(plan, main={})
        supplier_feed.save_shared_usdt_rate(None)
    elif state == "no currency rate":
        _offers(plan, main={"currency": "RUB", "usd_price": None})
    elif state == "no price":
        _offers(plan, main={"usd": "0"})
    elif state == "no price after a loss":
        link = _offers(plan, main={"usd": "16"})["main"]
        SupplierItem.objects.filter(pk=link.supplier_item_id).update(
            price_amount=0, usd_equivalent_price=0
        )
        supplier_watch.evaluate_periodic_watch_conditions()
    elif state == "spare too dear":
        _offers(plan, main={}, spare={"usd": "16"})
    elif state == "main without its rate":
        _offers(plan, main={"currency": "RUB", "usd_price": None}, spare={"usd": "12"})
    elif state == "loss beside a missing rate":
        _offers(plan, main={"usd": "16"}, spare={"currency": "RUB", "usd_price": None})
    elif state == "loss, the spare is cheaper":
        _offers(plan, main={"usd": "18"}, spare={"usd": "16"})
    else:
        assert state == "none"
    plan.refresh_from_db()
    return plan


MAIN, SPARE = "\u2068Supplier main\u2069", "\u2068Supplier spare\u2069"
FROM_MAIN = f"هر عدد را ۱,۰۰۰,۰۰۰ تومان از {MAIN} می‌خرید و هر فروش ۵۰۰,۰۰۰ تومان سود دارد."
FROM_SPARE = (
    f"فعلاً هر عدد را ۱,۲۰۰,۰۰۰ تومان از {SPARE} می‌خرید" " و هر فروش ۳۰۰,۰۰۰ تومان سود دارد."
)
NO_PROFIT = f"این پلن را از {MAIN} می‌خرید، ولی سودش معلوم نیست."
RAISE_IT = (
    "قیمت فروش را بیشتر کنید، یا اگر عمداً با ضرر می‌فروشید، در بخش «قیمت فروش پلن» تأییدش کنید."
)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("state", "tone", "said"),
    [
        (
            "none",
            "attention",
            "این پلن الان بدون تأمین‌کننده فروخته می‌شود و هر فروش ۳۰۰,۰۰۰ تومان سود دارد."
            " قیمت تأمین و موجودی آن را خودتان وارد می‌کنید.",
        ),
        ("main", "done", FROM_MAIN),
        (
            "silent",
            "attention",
            f"{MAIN} بیش از شش ساعت است جواب نمی‌دهد. {FROM_MAIN}",
        ),
        ("backup", "attention", f"{MAIN} موجودی ندارد. {FROM_SPARE}"),
        (
            "main too dear",
            "attention",
            f"قیمت {MAIN} از قیمتی که مشتری می‌پردازد بیشتر است. {FROM_SPARE}",
        ),
        (
            "main without its rate",
            "attention",
            f"قیمت {MAIN} به تومان حساب نمی‌شود، چون نرخ \u2068RUB\u2069 ثبت نشده است. {FROM_SPARE}",
        ),
        (
            "nobody",
            "problem",
            "فروش این پلن متوقف است، چون الان هیچ تأمین‌کننده‌ای آن را ندارد."
            " با موجود شدن یکی از آن‌ها، فروش دوباره شروع می‌شود.",
        ),
        (
            "removed",
            "problem",
            "فروش این پلن متوقف است، چون الان هیچ تأمین‌کننده‌ای آن را ندارد."
            " با موجود شدن یکی از آن‌ها، فروش دوباره شروع می‌شود.",
        ),
        (
            "loss",
            "problem",
            f"{MAIN} هر عدد را ۱,۶۰۰,۰۰۰ تومان می‌دهد، ولی مشتری ۱,۵۰۰,۰۰۰ تومان می‌پردازد."
            f" برای جلوگیری از ضرر، فروش متوقف شد. {RAISE_IT}",
        ),
        (
            "waiting",
            "attention",
            f"پیشنهاد {MAIN} با پلن فرق دارد و منتظر تأیید شماست."
            " تأییدش کنید تا قیمت تأمین و موجودی پلن از این پیشنهاد به‌روز شود.",
        ),
        (
            "misfit",
            "problem",
            f"پیشنهاد {MAIN} به این پلن نمی‌خورد. برای این پلن پیشنهاد دیگری انتخاب کنید.",
        ),
        (
            "unknown",
            "attention",
            f"موجودی {MAIN} مشخص نیست. فعلاً موجودی پلن در سایت عوض نمی‌شود.",
        ),
        ("no rate", "attention", f"نرخ تتر ثبت نشده است. {NO_PROFIT}"),
        ("no currency rate", "attention", f"نرخ \u2068RUB\u2069 ثبت نشده است. {NO_PROFIT}"),
        (
            "no price",
            "attention",
            f"قیمت این پیشنهاد در فهرست تأمین‌کننده صفر است. {NO_PROFIT}",
        ),
        (
            "no price after a loss",
            "problem",
            "قیمت این پیشنهاد در فهرست تأمین‌کننده صفر است. آخرین قیمت تأمین این پلن ۱,۶۰۰,۰۰۰"
            " تومان است، ولی مشتری ۱,۵۰۰,۰۰۰ تومان می‌پردازد."
            f" برای جلوگیری از ضرر، فروش متوقف شد. {RAISE_IT}",
        ),
    ],
)
def test_the_outcome_of_a_plan_is_one_line(state: str, tone: str, said: str) -> None:
    assert supplier_watch_admin.outcome(_scene(state).pk) == (said, tone)


@pytest.mark.django_db
def test_the_outcome_names_the_supplier_that_says_nothing_and_not_one_that_ran_out() -> None:
    plan = _make_plan()
    _offers(
        plan,
        main={"stock_status": "out_of_stock", "available": 0},
        spare={"stock_status": "unknown", "available": None},
    )
    assert supplier_watch_admin.outcome(plan.pk)[0].startswith(f"موجودی {SPARE} مشخص نیست.")


@pytest.mark.django_db
def test_an_accepted_loss_and_a_plan_switched_off_are_part_of_the_outcome(owner: User) -> None:
    plan = _scene("loss")
    supplier_watch.save_sale_price(
        plan_id=plan.pk,
        token=supplier_watch.build_price_token(plan),
        user=owner,
        new_sale_price=Decimal(1_500_000),
        min_profit=None,
        confirm_loss=Decimal(1_500_000),
    )
    text, tone = supplier_watch_admin.outcome(plan.pk)
    assert tone == "attention" and text.endswith("و هر فروش ۱۰۰,۰۰۰ تومان ضرر دارد.")

    Plan.objects.filter(pk=plan.pk).update(is_available=False)
    text, tone = supplier_watch_admin.outcome(plan.pk)
    assert tone == "attention" and "گزینه‌ی «در حال فروش» آن خاموش است" in text
    empty = _make_plan(slug="empty")
    _offers(empty, last={"stock_status": "out_of_stock", "available": 0})
    Plan.objects.filter(pk=empty.pk).update(stock_quantity=0)
    text, tone = supplier_watch_admin.outcome(empty.pk)
    assert tone == "problem" and "دوباره شروع می‌شود" not in text
    assert text.endswith("این پلن فروخته نمی‌شود، چون موجودی فروشگاه آن صفر است.")


# What the pages say in each of these states

# Words of the time when a cost was typed and approved by hand and the check could be paused.
OLD_WORDS = (
    "ثبت‌شده:",
    "تأیید قیمت تأمین",
    "بازبینی قیمت",
    "مبنای قیمت",
    "تأیید دوباره",
    "دوباره تأیید",
    "آماده حساب شود",
    "خاموش",
    "برآورد",
)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("state", "label", "in_use", "steps", "problems"),
    [
        ("none", "بدون تأمین‌کننده", None, ["انتخاب تأمین‌کننده"], None),
        ("main", "آماده", 0, [], set()),
        ("alone", "آماده", 0, [], set()),
        ("backup", "خرید از جایگزین", 1, [], set()),
        ("main too dear", "خرید از جایگزین", 1, [], set()),
        (
            "nobody",
            "هیچ تأمین‌کننده‌ای موجود ندارد",
            None,
            ["انتخاب تأمین‌کننده‌ی دیگر"],
            {"stopped"},
        ),
        (
            "loss",
            "فروش متوقف به‌خاطر ضرر",
            None,
            ["تغییر قیمت فروش"],
            {"stopped", "below_cost"},
        ),
        ("waiting", "در انتظار تأیید", None, ["مقایسه و تأیید"], {"waiting"}),
        ("misfit", "به پلن نمی‌خورد", None, ["انتخاب پیشنهاد دیگر"], {"misfits"}),
        (
            "removed",
            "هیچ تأمین‌کننده‌ای موجود ندارد",
            None,
            ["انتخاب پیشنهاد دیگر"],
            {"stopped", "misfits"},
        ),
        ("unknown", "موجودی نامشخص", None, ["انتخاب پیشنهاد دیگر"], {"supply"}),
        ("silent", "فهرست قدیمی", 0, ["انتخاب پیشنهاد دیگر"], {"supply"}),
        ("no rate", "آماده", 0, ["ثبت نرخ"], {"supply"}),
        ("no currency rate", "آماده", 0, ["ثبت نرخ"], {"supply"}),
        ("no price", "آماده", 0, ["انتخاب پیشنهاد دیگر"], {"supply"}),
        (
            "no price after a loss",
            "فروش متوقف به‌خاطر ضرر",
            None,
            ["تغییر قیمت فروش", "انتخاب پیشنهاد دیگر"],
            {"stopped", "below_cost"},
        ),
        # The only one who can type the rate is told so, whoever the plan is supplied from now.
        ("main without its rate", "خرید از جایگزین", 1, ["ثبت نرخ"], {"supply"}),
        (
            "loss beside a missing rate",
            "فروش متوقف به‌خاطر ضرر",
            None,
            ["ثبت نرخ", "تغییر قیمت فروش"],
            {"stopped", "below_cost", "supply"},
        ),
    ],
)
def test_every_state_of_a_plan_reads_right_on_its_page_and_in_the_list(
    panel: Client,
    state: str,
    label: str,
    in_use: int | None,
    steps: list[str],
    problems: set[str] | None,
) -> None:
    plan = _scene(state)
    page = panel.get(_plan_url(plan))
    body = page.content.decode()
    main = body.split('id="watch-plan-title"', 1)[1]
    assert page.context["supply_label"] == label
    assert [step["label"] for step in page.context["decisions"]] == steps
    cards = page.context["link_cards"]
    assert [i for i, card in enumerate(cards) if card["is_in_use"]] == (
        [] if in_use is None else [in_use]
    )
    assert main.count("تأمین‌کننده‌ی فعلی") == int(in_use is not None)
    # Each thing is said once: neither the lead nor a task repeats another or the pill.
    said = [page.context["lead"], *(step["text"] for step in page.context["decisions"])]
    sentences = [part for text in said for part in str(text).split(". ") if part]
    assert len(sentences) == len(set(sentences)) and label not in sentences

    listed = panel.get(WATCH, {"filter": "all"})
    rows = listed.context["plan_rows"]
    if problems is None:
        assert not rows
    else:
        (row,) = rows
        assert (row["state_label"], row["problems"]) == (label, problems)
        assert listed.context["attention_count"] == int(bool(problems))
        assert row["supplier_label"] == ("Supplier spare" if in_use == 1 else "Supplier main")
        for kind in ("stopped", "below_cost", "waiting", "misfits", "supply"):
            shown = panel.get(WATCH, {"filter": kind}).context["plan_rows"]
            assert bool(shown) == (kind in problems), kind
    overview = listed.content.decode().split('id="watch-plans-heading"', 1)[1]
    for word in OLD_WORDS:
        assert word not in main and word not in overview, word


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("state", "pills"),
    [
        ("main", ["آماده", "آماده"]),
        ("spare too dear", ["آماده", "گران‌تر از قیمت فروش"]),
        ("main too dear", ["گران‌تر از قیمت فروش", "آماده"]),
        ("loss", ["گران‌تر از قیمت فروش", "ناموجود"]),
        ("no price", ["آماده"]),
        ("no price after a loss", ["قیمت نامشخص"]),
        ("main without its rate", ["قیمت نامشخص", "آماده"]),
    ],
)
def test_an_offer_passed_over_for_its_price_says_so(
    panel: Client, state: str, pills: list[str]
) -> None:
    """It said «آماده» beside a sentence that no backup was ready."""
    plan = _scene(state)
    cards = panel.get(_plan_url(plan)).context["link_cards"]
    assert [str(card["state_label"]) for card in cards] == pills
    for card, pill in zip(cards, pills, strict=True):
        offer = panel.get(
            reverse("admin:catalog_product_supplier_offer", args=[card["link"].supplier_item_id])
        )
        assert [one["state_label"] for one in offer.context["cards"]] == [pill]


@pytest.mark.django_db
def test_a_cost_in_a_list_stands_beside_the_supplier_who_asks_it(panel: Client) -> None:
    _scene("loss, the spare is cheaper")
    (row,) = panel.get(WATCH, {"filter": "all"}).context["plan_rows"]
    shown = (row["cost_display"], row["cost_quote"], row["supplier_label"])
    assert shown == ("۱,۶۰۰,۰۰۰ تومان", "$16.00", "Supplier spare")
    cell = panel.get(reverse("admin:catalog_plan_changelist")).content.decode()
    assert "<bdi>Supplier spare</bdi>" in cell and "<bdi>Supplier main</bdi>" not in cell


@pytest.mark.django_db
def test_a_cost_that_cannot_be_counted_makes_no_profit_anywhere(panel: Client) -> None:
    plan = _scene("no rate")
    listed = panel.get(reverse("admin:catalog_plan_changelist")).content.decode()
    assert re.search(r'<td class="field-margin [^>]*>حساب نشده<', listed)
    # The box is open again, and says what its figure is for until the rate is typed.
    form = panel.get(reverse("admin:catalog_plan_change", args=[plan.pk])).context["adminform"].form
    assert not form.fields["cost_price"].disabled
    assert "اگر قیمت فروش از این عدد کمتر باشد، فروش متوقف می‌شود" in str(
        form.fields["cost_price"].help_text
    )


@pytest.mark.django_db
def test_a_loss_that_a_discount_makes_is_settled_at_the_discount(panel: Client) -> None:
    """The page said to raise the sale price, and its form refused every higher one."""
    supplier_feed.save_shared_usdt_rate(100_000)
    plan = _make_plan(cost_price=500_000, sale_price=1_500_000, promo_price=900_000)
    _offers(plan, main={})
    wanted = "تخفیف را اصلاح یا حذف کنید، یا اگر عمداً با ضرر می‌فروشید،"
    text, _tone = supplier_watch_admin.outcome(plan.pk)
    assert "مشتری ۹۰۰,۰۰۰ تومان می‌پردازد" in text and wanted in text
    (step,) = panel.get(_plan_url(plan)).context["decisions"]
    assert step["label"] == "اصلاح تخفیف" and wanted in step["text"]
    assert "قیمت فروش را بیشتر" not in text + step["text"]


@pytest.mark.django_db
def test_the_head_of_a_plan_shows_what_open_orders_and_the_operators_count_leave(
    panel: Client, owner: User
) -> None:
    plan = _scene("alone")
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=5, max_quantity=3)
    page = panel.get(_plan_url(plan))
    assert (page.context["stock_display"], page.context["own_stock_display"]) == (
        "۱۰ عدد",
        "۵ عدد",
    )
    assert "که مشتری‌ها سفارش داده‌اند" not in page.content.decode()
    plan.refresh_from_db()
    lines = [OrderLine(plan=plan, quantity=3)]
    place_order(user=owner, lines=lines, email="buyer@gmail.com")
    page = panel.get(_plan_url(plan))
    assert page.context["stock_display"] == "۷ عدد"
    assert "جز ۳ عدد که مشتری‌ها سفارش داده‌اند" in page.content.decode()
    assert "موجودی فروشگاه: ۲ عدد" in page.content.decode()


@pytest.mark.django_db
def test_a_link_counts_the_orders_its_own_list_cannot_know_of(owner: User) -> None:
    plan = _scene("main")
    lines = [OrderLine(plan=plan, quantity=1)]
    item = place_order(user=owner, lines=lines, email="buyer@gmail.com").items.get()
    delivered_at = timezone.now()
    sent = OrderItemEvent(
        order_item=item,
        from_status=OrderItem.Status.QUEUED,
        to_status=OrderItem.Status.DELIVERED,
        actor=OrderItemEvent.Actor.OPERATOR,
    )
    for key, minutes in (("main", -1), ("spare", 1)):
        SupplierSnapshot.objects.filter(key=key).update(
            fetched_at=delivered_at + timedelta(minutes=minutes)
        )
    counted = {}
    delivered = {OrderItem.Status.DELIVERED, OrderItem.Status.REPLACEMENT_REQUESTED}
    # A refund needs its own payment record, which this has not.
    statuses = set(OrderItem.Status) - {OrderItem.Status.REFUNDED}
    for status in sorted(statuses, key=lambda one: one in delivered):
        if status in delivered and sent.pk is None:
            sent.save()
        OrderItem.objects.filter(pk=item.pk).update(
            status=status,
            delivered_at=delivered_at if status in delivered else None,
            cancel_reason=OrderItem.CancelReason.EXPIRED_UNPAID,
        )
        links = supplier_watch.plan_links([plan.pk]).order_by("priority")
        counted[status] = [(link.units_waiting, link.units_delivered) for link in links]
    waiting = {"PENDING_PAYMENT", "AWAITING_INPUT", "QUEUED"}
    assert waiting < set(counted)
    # The main list was read before the delivery, so the unit is still on it.
    for status in delivered:
        assert counted.pop(status) == [(0, 1), (0, 0)], status
    for status, units in counted.items():
        assert units == ([(1, 0)] * 2 if status in waiting else [(0, 0)] * 2), status


@pytest.mark.django_db
def test_every_action_on_a_supplier_says_what_came_of_it(panel: Client) -> None:
    plan = _scene("main")
    cards = panel.get(_plan_url(plan)).context["link_cards"]

    def told(address: str, **sent: str) -> tuple[str, str]:
        (message,) = panel.post(address, sent, follow=True).context["messages"]
        return message.level_tag, str(message)

    from_spare = FROM_SPARE.replace("فعلاً هر", "هر")
    assert told(cards[1]["primary_url"]) == (
        "success",
        f"تأمین‌کننده‌ی اصلی این پلن عوض شد. {from_spare}",
    )
    assert told(cards[0]["move_url"], direction="up") == (
        "success",
        f"ترتیب تأمین‌کننده‌ها عوض شد. {FROM_MAIN}",
    )
    assert told(cards[0]["remove_url"]) == (
        "success",
        f"اتصال تأمین‌کننده حذف شد. {from_spare}",
    )
    level, text = told(cards[1]["remove_url"])
    assert level == "warning"
    assert text.startswith("اتصال تأمین‌کننده حذف شد. این پلن الان بدون تأمین‌کننده فروخته می‌شود")
    level, text = told(cards[1]["remove_url"])
    assert level == "error" and "می‌خرید" not in text


@pytest.mark.django_db
def test_an_old_price_entry_and_an_alert_still_read_well_in_the_history(
    panel: Client, owner: User
) -> None:
    plan = _scene("alone")
    old = ["پیشنهاد مرجع: Supplier main", "قیمت تأمین از ۲,۰۰۰,۰۰۰ تومان به ۱,۰۰۰,۰۰۰ تومان"]
    LogEntry.objects.log_actions(
        user_id=owner.pk,
        queryset=Plan.objects.filter(pk=plan.pk),
        action_flag=CHANGE,
        change_message=json.dumps([{"changed": {"fields": old}}], ensure_ascii=False),
        single_object=True,
    )
    SupplierAlert.objects.create(
        dedupe_key="in-history",
        kind=SupplierAlert.Kind.PRICE_HIKE,
        plan=plan,
        supplier=SupplierSnapshot.objects.get(),
        title="هشدار قیمت",
        created_at=timezone.now(),
    )
    assert _send_price(panel, plan, new_sale_price="1600000").status_code == 302
    history = [event["lines"] for event in panel.get(_plan_url(plan)).context["history"]]
    assert old in history and ["هشدار قیمت"] in history
    assert [
        "قیمت فروش از ۱,۵۰۰,۰۰۰ تومان به ۱,۶۰۰,۰۰۰ تومان",
        "قیمت تأمین در همان لحظه: ۱,۰۰۰,۰۰۰ تومان",
    ] in history


@pytest.mark.django_db
def test_a_cost_nobody_can_count_is_no_figure_beside_the_quote(panel: Client) -> None:
    plan = _scene("no currency rate")
    page = panel.get(_plan_url(plan))
    (row,) = panel.get(WATCH, {"filter": "all"}).context["plan_rows"]
    for shown in (page.context, row):
        assert (shown["cost_display"], shown["cost_quote"]) == ("حساب نشده", "10 RUB")
        assert shown["margin_display"] == ""
    # A price is still weighed against the last cost, and the form says that it is the last.
    form = page.content.decode().split('class="watch-approval-form"', 1)[1]
    assert re.search(r"آخرین قیمت تأمین هر عدد <strong>۱,۲۰۰,۰۰۰ تومان</strong>", form)


@pytest.mark.django_db
def test_the_plan_form_marks_the_supplier_in_use(panel: Client) -> None:
    plan = _scene("backup")
    form = panel.get(reverse("admin:catalog_plan_change", args=[plan.pk])).content.decode()
    supply = form.split('class="plan-supply__links"', 1)[1].split("plan-supply__foot", 1)
    main, spare = supply[0].split("</li>")[:2]
    assert "ناموجود" in main and "تأمین‌کننده‌ی فعلی" not in main
    assert "Supplier spare" in spare and "تأمین‌کننده‌ی فعلی" in spare
    assert "<strong>۱,۲۰۰,۰۰۰ تومان</strong>" in supply[1]
    assert "<strong>۳۰۰,۰۰۰ تومان</strong>" in supply[1]


@pytest.fixture
def three_suppliers(transactional_db: Any) -> tuple[Plan, list[int]]:
    plan = _make_plan()
    items = [
        _make_supplier_and_item(key=key, product_id=key)[1] for key in ("first", "second", "third")
    ]
    return plan, [supplier_watch.add_plan_link(plan.pk, item.pk).pk for item in items]


def _order(plan: Plan) -> list[int]:
    links = PlanSupplierLink.objects.filter(plan=plan).order_by("priority")
    return list(links.values_list("pk", flat=True))


@pytest.mark.browser
def test_a_double_press_moves_a_supplier_one_step(
    open_panel: Callable[..., Page], three_suppliers: tuple[Plan, list[int]]
) -> None:
    plan, (first, second, third) = three_suppliers
    page = open_panel(_plan_url(plan))
    slow = page.context.new_cdp_session(page)
    slow.send("Network.enable")
    slow.send(
        "Network.emulateNetworkConditions",
        {"offline": False, "latency": 300, "downloadThroughput": -1, "uploadThroughput": -1},
    )

    button = middle(page, "button[value=up] >> nth=-1")
    page.mouse.click(*button)
    page.wait_for_timeout(150)
    page.mouse.click(*button)

    expect(page.locator(".panel-flash")).to_be_visible(timeout=30_000)
    assert _order(plan) == [first, third, second]


@pytest.mark.browser
def test_a_form_whose_answer_was_lost_can_be_sent_again_after_back(
    open_panel: Callable[..., Page], three_suppliers: tuple[Plan, list[int]]
) -> None:
    plan, (first, second, third) = three_suppliers
    page = open_panel(_plan_url(plan))
    held = hold_posts(page)
    up = "button[value=up] >> nth=-1"
    press(page, middle(page, up))
    held[0].abort("connectionreset")
    page.wait_for_timeout(500)
    assert page.url.startswith("chrome-error:")

    page.go_back()
    press(page, middle(page, up))

    assert len(held) == 2
    finish(page, held[1])
    assert _order(plan) == [first, third, second]
