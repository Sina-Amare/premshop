"""The panel's first page beyond the waiting work: the owner's steps to a finished shop, and
the frequent tasks, each only for the accounts that may do them."""

from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog import plan_matching, supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    Product,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.catalog.tests.test_supplier_watch import _make_plan, _make_supplier_and_item
from apps.core.panel_links import with_return_to
from apps.orders import services as order_services
from apps.orders.models import UnpaidExpirySweep

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner() -> User:
    return User.objects.create_superuser("owner@example.test")


def staff(*codenames: str) -> User:
    user = User.objects.create_user("staff@example.test", is_staff=True)
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    return user


def home(client: Any, user: User) -> Any:
    client.force_login(user)
    return client.get(reverse("admin:index"))


def steps(response: Any) -> dict[str, Any]:
    return {step.key: step for step in response.context["setup_steps"]}


def test_the_steps_lead_from_suppliers_to_publishing(client, owner):
    linked, bare = _make_plan(slug="linked"), _make_plan(slug="bare", status="draft")
    _, item = _make_supplier_and_item(key="sup", product_id="1")
    supplier_watch.add_plan_link(linked.pk, item.pk)

    response = home(client, owner)

    found = steps(response)
    assert list(found) == ["offers", "drafts"]
    offers = found["offers"]
    assert offers.is_next and not offers.is_done
    assert offers.left == "از ۲ پلن، ۱ پلن هنوز تأمین‌کننده ندارد."
    # The link lands on the plan itself, and the page names it before it is pressed.
    assert offers.following == plan_matching.next_plan_without_supplier() == bare
    # Finishing the plans leads back to this list and its next step.
    assert offers.url == with_return_to(
        f"{reverse('admin:catalog_product_supplier_offers')}?plan={bare.pk}", reverse("admin:index")
    )
    assert client.get(offers.url).status_code == 200
    drafts = found["drafts"]
    assert drafts.left == "۱ محصول هنوز در فروشگاه نیست."
    assert client.get(drafts.url).context["cl"].result_count == 1
    body = response.content.decode()
    # One step is the obvious next one; the others stay quiet.
    assert body.count('data-state="next"') == 1
    assert 'data-step="offers" data-state="next"' in body


def test_a_finished_step_is_marked_and_a_finished_setup_disappears(client, owner):
    plan = _make_plan(slug="done", status="draft")
    _, item = _make_supplier_and_item(key="sup", product_id="1")
    supplier_watch.add_plan_link(plan.pk, item.pk)

    response = home(client, owner)
    found = steps(response)
    assert found["offers"].is_done and found["drafts"].is_next
    body = response.content.decode()
    done = body.split('data-step="offers" data-state="done"', 1)[1].split("</li>", 1)[0]
    # Done is written, not only drawn, and leaves nothing to press.
    assert "انجام شده" in done and "<a " not in done

    Product.objects.update(status=Product.Status.ACTIVE)
    response = home(client, owner)
    assert response.context["setup_steps"] == []
    assert "تکمیل راه‌اندازی فروشگاه" not in response.content.decode()


def test_what_is_retired_or_bought_by_hand_does_not_keep_the_setup_open(client, owner):
    """A sold product is never deleted, so a draft or a plan switched off is where it stays. One
    that was published without a supplier is bought by hand, also when a list has it."""
    retired, stopped = _make_plan(slug="retired"), _make_plan(slug="stopped")
    by_hand = _make_plan(slug="by-hand")
    Product.objects.filter(pk=by_hand.product_id).update(name="Mastodon")
    _make_supplier_and_item(key="sup", product_id="1")
    line = order_services.OrderLine(plan=retired, quantity=1)
    order_services.place_order(user=owner, lines=[line], email="buyer@gmail.com")
    Product.objects.filter(pk=retired.product_id).update(status=Product.Status.DRAFT)
    _make_plan(slug="new", status="draft")
    found = steps(home(client, owner))
    assert not found["offers"].is_done
    assert found["offers"].left == "از ۳ پلن، ۱ پلن هنوز تأمین‌کننده ندارد."
    # As many as the list behind the link.
    assert found["drafts"].left == "۲ محصول هنوز در فروشگاه نیست."
    assert client.get(found["drafts"].url).context["cl"].result_count == 2

    Product.objects.filter(slug="new").update(status=Product.Status.ACTIVE)
    assert home(client, owner).context["setup_steps"] == []
    Plan.objects.filter(pk__in=[retired.pk, stopped.pk]).update(is_available=False)
    response = home(client, owner)
    assert response.context["setup_steps"] == []
    # The plan no list has is still on its own page, for the day one has it.
    page = client.get(reverse("admin:catalog_product_supplier_watch"), {"filter": "missing"})
    assert "Mastodon" in [group["product"].name for group in page.context["unsupplied_groups"]]


def test_no_supplier_is_chosen_before_a_list_has_come(client, owner):
    _make_plan(slug="new", status="draft")
    assert not steps(home(client, owner))["offers"].is_done


def test_a_list_that_never_came_does_not_hold_back_the_plans(client, owner, monkeypatch):
    _make_plan(slug="plan", status="draft")
    monkeypatch.setattr(supplier_feed, "is_api_configured_for", lambda key: key in ("good", "bad"))
    SupplierSnapshot.objects.all().delete()
    _make_supplier_and_item(key="good", product_id="1")
    _make_supplier_and_item(key="bad", product_id="2", fetched_at=None)
    # A supplier that was only ever typed in by hand has no list to refresh.
    _make_supplier_and_item(key="manual", product_id="3", fetched_at=None)

    found = steps(home(client, owner))
    assert found["suppliers"].left == "فهرست ۱ تأمین‌کننده هنوز دریافت نشده است."
    assert not found["suppliers"].is_next and found["offers"].is_next
    assert client.get(found["suppliers"].url).context["shown_count"] == 1

    SupplierSnapshot.objects.update(fetched_at=None)
    assert steps(home(client, owner))["suppliers"].is_next

    # Once each list came, the step is finished for good: growing old is daily work.
    SupplierSnapshot.objects.update(fetched_at=timezone.now() - timedelta(days=3))
    assert steps(home(client, owner))["suppliers"].is_done


def test_the_steps_and_the_supply_figures_are_the_owners_alone(client):
    _make_plan(slug="plan", status="draft")
    response = home(client, staff("view_product", "view_plan", "change_plan"))
    assert response.context["setup_steps"] == []
    assert response.context["supply_watch"] is None
    assert reverse("admin:catalog_product_supplier_offers") not in response.content.decode()


@pytest.mark.parametrize(
    "permissions,offered,refused",
    [
        (["add_product", "view_product"], ["catalog_product_add"], ["orders_discountcode_add"]),
        (["change_plan"], ["catalog_plan_changelist"], ["catalog_product_add"]),
        (["view_plan"], [], ["catalog_plan_changelist"]),
        (["add_discountcode"], ["orders_discountcode_add"], ["orders_order_holiday"]),
        (["change_holiday"], ["orders_order_holiday"], ["orders_order_support_lookup"]),
        (
            ["view_order"],
            ["orders_order_support_lookup", "orders_order_changelist"],
            ["orders_order_reconciliation"],
        ),
        (
            ["view_order", "view_payment", "view_refund"],
            ["orders_order_reconciliation"],
            ["catalog_product_supplier_offers"],
        ),
    ],
)
def test_each_account_is_offered_only_the_tasks_it_may_do(client, permissions, offered, refused):
    response = home(client, staff(*permissions))
    urls = [task["url"].split("?", 1)[0] for task in response.context["tasks"]]
    for name in offered:
        assert reverse(f"admin:{name}") in urls, name
    for name in refused:
        assert reverse(f"admin:{name}") not in urls, name
    for task in response.context["tasks"]:
        assert client.get(task["url"]).status_code == 200, task


def test_the_owners_tasks_all_open(client, owner):
    response = home(client, owner)
    assert len(response.context["tasks"]) == 9
    for task in response.context["tasks"]:
        assert client.get(task["url"]).status_code == 200, task


def test_an_account_with_no_access_is_told_who_can_give_it(client):
    body = home(client, staff()).content.decode()
    assert "حساب شما هنوز به هیچ بخشی از پنل دسترسی ندارد." in body
    assert "کارهای پرتکرار" not in body and "فعلاً کاری نمانده است." not in body


def jobs(client: Any, user: User) -> dict[str, Any]:
    # While unpaid orders are cancelled on time, nothing of the server's own comes first.
    UnpaidExpirySweep.objects.update_or_create(
        defaults={"last_success_at": timezone.now(), "processed_count": 0, "overdue_count": 0}
    )
    return {job.key: job for job in home(client, user).context["work"]["jobs"]}


def test_stopped_plans_and_a_waiting_link_are_lines_that_open_what_they_count(client, owner):
    supplier_feed.save_shared_usdt_rate(290_000)
    loss = _make_plan(slug="loss", cost_price=100_000, sale_price=200_000)
    _, dear = _make_supplier_and_item(key="sup", product_id="1", price="50", usd_price="50")
    empty = _make_plan(slug="empty", sale_price=9_000_000)
    _, gone = _make_supplier_and_item(
        key="sup", product_id="2", stock_status="out_of_stock", available=0
    )
    waiting = _make_plan(slug="waiting", sale_price=9_000_000)
    _, other = _make_supplier_and_item(key="sup", product_id="3", name="ChatGPT Plus 12M")
    for plan, offer in ((loss, dear), (empty, gone), (waiting, other)):
        supplier_watch.add_plan_link(plan.pk, offer.pk)

    found = jobs(client, owner)

    # What nobody can buy comes first: every hour of it is a lost sale.
    assert list(found)[0] == "stopped"
    assert (found["stopped"].count, found["stopped"].tone) == (2, "problem")
    watch = reverse("admin:catalog_product_supplier_watch")
    assert found["stopped"].url == f"{watch}?filter=stopped"
    page = client.get(found["stopped"].url)
    assert {row["plan"].pk for row in page.context["plan_rows"]} == {loss.pk, empty.pk}
    assert found["waiting"].count == 1
    assert found["waiting"].url == reverse(
        "admin:catalog_product_supplier_watch_plan", args=[waiting.pk]
    )
    # The same plan is never told twice, once by its trouble and once as «needs a look».
    assert "attention" not in found and "rate" not in found


@pytest.mark.parametrize(
    ("rate", "age", "told"),
    [(290_000, 23, ""), (290_000, 25, "نرخ تتر قدیمی است"), (None, 0, "نرخ تتر ثبت نشده است")],
)
def test_an_old_or_missing_rate_is_a_line_that_opens_where_it_is_typed(
    client, owner, rate, age, told
):
    if rate:
        supplier_feed.save_shared_usdt_rate(rate)
    SupplierSettings.objects.update(usdt_rate_at=timezone.now() - timedelta(hours=age))
    plan = _make_plan(slug="linked", sale_price=9_000_000)
    assert "rate" not in jobs(client, owner), "no cost is counted with it yet"
    _, item = _make_supplier_and_item(key="sup", product_id="1")
    supplier_watch.add_plan_link(plan.pk, item.pk)

    line = jobs(client, owner).get("rate")

    assert (line.text if line else "") == told
    if line:
        page = client.get(line.url)
        assert (
            page.status_code == 200
            and f'id="{line.url.partition("#")[2]}"' in page.content.decode()
        )


def test_a_plan_its_supplier_lacks_is_among_the_sold_out_ones(client, owner):
    plan = _make_plan(slug="empty")
    assert home(client, owner).context["attention"]["sold_out"] == []
    Plan.objects.filter(pk=plan.pk).update(supplier_stock=0)
    assert home(client, owner).context["attention"]["sold_out"] == [plan]
