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
from apps.catalog.models import Plan, Product, SupplierSnapshot
from apps.catalog.tests.test_supplier_watch import _make_plan, _make_supplier_and_item
from apps.core.panel_links import with_return_to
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
    assert list(found) == ["offers", "links", "drafts"]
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
    # One link waits: it opens on the page of its own plan, where the approval is given.
    # All of them are left, so the total would only repeat the number.
    assert found["links"].left == "۱ اتصال هنوز تأیید نشده است."
    assert found["links"].url == reverse(
        "admin:catalog_product_supplier_watch_plan", args=[linked.pk]
    )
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
    link = supplier_watch.add_plan_link(plan.pk, item.pk)
    supplier_watch.verify_plan_link(link.pk, user=owner)

    response = home(client, owner)
    found = steps(response)
    assert found["offers"].is_done and found["links"].is_done and found["drafts"].is_next
    body = response.content.decode()
    done = body.split('data-step="offers" data-state="done"', 1)[1].split("</li>", 1)[0]
    # Done is written, not only drawn, and leaves nothing to press.
    assert "انجام شده" in done and "<a " not in done

    Product.objects.update(status=Product.Status.ACTIVE)
    response = home(client, owner)
    assert response.context["setup_steps"] == []
    assert "تکمیل راه‌اندازی فروشگاه" not in response.content.decode()


def test_a_list_that_never_came_does_not_hold_back_the_plans(client, owner, monkeypatch):
    _make_plan(slug="plan")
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
    assert len(response.context["tasks"]) == 8
    for task in response.context["tasks"]:
        assert client.get(task["url"]).status_code == 200, task


def test_an_account_with_no_access_is_told_who_can_give_it(client):
    body = home(client, staff()).content.decode()
    assert "این حساب هنوز به هیچ بخشی از پنل دسترسی ندارد." in body
    assert "کارهای پرتکرار" not in body and "فعلاً کاری منتظر رسیدگی نیست." not in body


def test_a_loss_and_a_waiting_link_are_lines_that_open_what_they_count(client, owner):
    # While unpaid orders are cancelled on time, nothing of the server's own comes first.
    UnpaidExpirySweep.objects.create(
        last_success_at=timezone.now(), processed_count=0, overdue_count=0
    )
    supplier_feed.save_shared_usdt_rate(290_000)
    # The buying price is far above the sale price once the offer is approved.
    loss = _make_plan(slug="loss", cost_price=100_000, sale_price=200_000)
    _, item = _make_supplier_and_item(key="sup", product_id="1", price="50", usd_price="50")
    link = supplier_watch.add_plan_link(loss.pk, item.pk)
    supplier_watch.verify_plan_link(link.pk, user=owner)
    waiting = _make_plan(slug="waiting", sale_price=9_000_000)
    _, other = _make_supplier_and_item(key="sup", product_id="2")
    supplier_watch.add_plan_link(waiting.pk, other.pk)

    jobs = {job.key: job for job in home(client, owner).context["work"]["jobs"]}

    assert jobs["below_cost"].count == 1 and jobs["below_cost"].tone == "problem"
    assert list(jobs)[0] == "below_cost"
    assert jobs["unverified"].count == 1
    # The same plan is never told twice, once as a loss and once as «needs a look».
    assert "attention" not in jobs
    assert "loss" in str(Plan.objects.get(pk=loss.pk).product.slug)
    page = client.get(jobs["below_cost"].url)
    assert page.status_code == 200 and page.context["below_cost_count"] == 1
