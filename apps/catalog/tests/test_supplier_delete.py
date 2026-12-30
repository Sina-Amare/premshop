"""A supplier leaves the shop from the panel: with its offers, off its plans, and for good."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import pytest
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Page

from apps.accounts.models import User
from apps.catalog import supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    SupplierAlert,
    SupplierItem,
    SupplierItemChange,
    SupplierRefreshJob,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_plan_follows_supplier import Suppliers, _link, _now
from apps.catalog.tests.test_plan_follows_supplier import plan as plan
from apps.catalog.tests.test_plan_follows_supplier import suppliers as suppliers

DIRECTORY = reverse("admin:catalog_product_supplier")


def _page(key: str) -> str:
    return reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": key})


def _delete(key: str) -> str:
    return reverse("admin:catalog_product_supplier_delete", kwargs={"supplier_key": key})


def _read(answer: Any) -> str:
    """The page's words, without the marks that keep a name on its own side."""
    text = re.sub(r"<[^>]+>", " ", answer.content.decode())
    return " ".join(re.sub("[\u2068\u2069]", "", text).split())


@pytest.fixture
def panel(client: Client, suppliers: Suppliers) -> Client:
    client.force_login(User.objects.create_superuser(phone="+989120000001"))
    return client


def test_a_supplier_added_by_hand_is_deleted_from_its_page(panel: Client) -> None:
    made = supplier_feed.create_supplier(display_name="Kali Store", kind="website")
    for page in (DIRECTORY, _page(made.key)):
        assert f'href="{_delete(made.key)}' in panel.get(page).content.decode(), page

    asked = _read(panel.get(_delete(made.key)))
    assert "«Kali Store» حذف شود؟" in asked
    assert "حذف برگشت ندارد." in asked
    assert SupplierSnapshot.objects.filter(pk=made.pk).exists()

    answer = panel.post(_delete(made.key), follow=True)
    assert answer.redirect_chain == [(DIRECTORY, 302)]
    assert "تأمین‌کننده‌ی «Kali Store» حذف شد." in _read(answer)
    assert not SupplierSnapshot.objects.exists()
    assert panel.get(_page(made.key)).status_code == 404
    assert panel.get(_delete(made.key)).status_code == 404


def test_a_connected_supplier_does_not_come_back_by_itself(
    panel: Client, suppliers: Suppliers
) -> None:
    suppliers.says("kali", 7, 3)
    suppliers.says("rainy", 7, 3)
    suppliers.says("rainy", 8, 3)
    SupplierSnapshot.objects.filter(key="kali").update(display_name="Kali Store")
    assert "از صفحه‌ی تأمین‌کننده‌ها برش گردانید" in _read(panel.get(_delete("kali")))
    panel.post(_delete("kali"))

    SupplierSnapshot.objects.update(last_attempted_at=None)
    _batch, queued, skipped = supplier_feed.enqueue_all_configured_refreshes()
    assert ([job.supplier.key for job in queued], skipped) == (["rainy"], [])
    assert supplier_feed.enqueue_failed_refreshes()[1:] == ([], [])
    with pytest.raises(supplier_feed.SupplierNotConfiguredError):
        supplier_feed.enqueue_supplier_refresh("kali")
    with pytest.raises(supplier_feed.SupplierNotConfiguredError):
        supplier_feed.refresh_snapshot(key="kali")
    assert list(SupplierSnapshot.objects.values_list("key", flat=True)) == ["rainy"]
    assert not SupplierItem.objects.filter(supplier__key="kali").exists()
    # What the other one has stays.
    assert SupplierItem.objects.count() == 1 and SupplierItemChange.objects.exists()
    assert panel.get(_page("kali")).status_code == 404
    # Nor does the page wait for its first list.
    SupplierSnapshot.objects.update(last_error_code="")
    counts = panel.get(reverse("admin:catalog_product_supplier_status")).json()["overview"]
    assert counts["failed_connected_count"] == 0
    # Nobody else gets its name in the server's settings, and with it its key.
    assert supplier_feed.create_supplier(display_name="Kali", kind="website").key != "kali"


def test_a_deleted_connection_is_put_back_with_its_name(
    panel: Client, suppliers: Suppliers
) -> None:
    suppliers.says("kali", 7, 3)
    SupplierSnapshot.objects.filter(key="kali").update(display_name="Kali Store")
    panel.post(_delete("kali"))
    listed = panel.get(DIRECTORY)
    assert [one["name"] for one in listed.context["removed_suppliers"]] == ["Kali Store"]
    assert not listed.context["pending_slots"]

    answer = panel.post(DIRECTORY, {"action": "restore_supplier", "key": "kali"})
    assert answer.url == _page("kali")
    assert SupplierSnapshot.objects.get().label == "Kali Store"
    suppliers.read("kali")
    assert SupplierItem.objects.get().supplier.key == "kali"
    assert not panel.get(DIRECTORY).context["removed_suppliers"]
    # Asked for twice, or for one that was never deleted.
    for key in ("kali", "nobody"):
        assert panel.post(DIRECTORY, {"action": "restore_supplier", "key": key}).status_code == 302
    assert SupplierSnapshot.objects.count() == 1


def test_a_connection_that_left_the_server_is_not_offered_again(
    panel: Client, suppliers: Suppliers, settings: Any
) -> None:
    suppliers.says("kali", 7, 3)
    panel.post(_delete("kali"))
    settings.SUPPLIER_CONNECTIONS = {}
    assert not panel.get(DIRECTORY).context["removed_suppliers"]


def test_a_plan_goes_on_with_its_next_supplier(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("kali", 7, 3), suppliers.says("rainy", 8, 5))
    asked = _read(panel.get(_delete("kali")))
    assert "تأمین‌کننده‌ی دیگری هم دارد" in asked
    assert "بدون تأمین‌کننده می‌ماند" not in asked
    panel.post(_delete("kali"))
    assert _now(plan) == (2_320_000, 5, "rainy")
    assert [link.priority for link in PlanSupplierLink.objects.all()] == [1]


def test_the_page_says_which_plan_is_left_without_a_supplier(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("kali", 7, 0))
    assert _now(plan)[1] == 0
    asked = _read(panel.get(_delete("kali")))
    assert f"پلن «{plan.product.name}، {plan.title}» بدون تأمین‌کننده می‌ماند" in asked
    panel.post(_delete("kali"))
    # As when its last link is taken away: the stock and the cost are the operator's own again.
    assert _now(plan) == (2_088_000, None, "")
    assert not PlanSupplierLink.objects.exists()


def test_an_offer_that_goes_too_never_moves_the_price(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    """The dearer second offer of the same supplier stands before the one that stays. Used for a
    moment while the first goes, it would raise the price for good."""
    first = suppliers.says("kali", 7, 3)
    dear = SupplierItem.objects.get(pk=first.pk)
    dear.pk, dear.product_id, dear.price_amount = None, "dear", 11
    dear.usd_equivalent_price = 11
    dear.save()
    Plan.objects.filter(pk=plan.pk).update(min_profit=1_000_000)
    _link(plan, first, dear, suppliers.says("rainy", 8, 5))
    assert _now(plan)[2] == "kali"
    before = Plan.objects.get(pk=plan.pk).sale_price
    panel.post(_delete("kali"))
    assert _now(plan) == (2_320_000, 5, "rainy")
    assert plan.sale_price == before


def test_a_list_that_arrives_after_the_delete_brings_nothing_back(
    panel: Client, suppliers: Suppliers, monkeypatch: pytest.MonkeyPatch
) -> None:
    suppliers.says("kali", 7, 3)
    SupplierSnapshot.objects.update(last_attempted_at=None)
    job = supplier_feed.enqueue_supplier_refresh("kali")
    answer = suppliers._answer

    def deleted_meanwhile(**kwargs: Any) -> Any:
        assert panel.post(_delete("kali")).status_code == 302
        return answer(**kwargs)

    monkeypatch.setattr(supplier_feed, "fetch_upstream_products", deleted_meanwhile)
    assert supplier_feed.run_supplier_refresh_job(job.pk) is None
    assert not SupplierSnapshot.objects.exists()
    assert not SupplierRefreshJob.objects.exists()


def test_its_alerts_go_with_it(panel: Client, suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("kali", 7, 3))
    suppliers.says("kali", 7, 0)
    supplier_watch.evaluate_periodic_watch_conditions()
    assert SupplierAlert.objects.exists()
    panel.post(_delete("kali"))
    assert not SupplierAlert.objects.exists()


def test_only_the_owner_deletes_and_only_by_pressing(client: Client, suppliers: Suppliers) -> None:
    made = supplier_feed.create_supplier(display_name="Kali Store", kind="website")
    assert client.post(_delete(made.key)).status_code == 302
    staff = User.objects.create_user(phone="+989120000002", is_staff=True)
    staff.user_permissions.set(Permission.objects.filter(content_type__app_label="catalog"))
    client.force_login(staff)
    for ask in (client.get, client.post):
        assert ask(_delete(made.key)).status_code == 403
    assert client.post(DIRECTORY, {"action": "restore_supplier", "key": "x"}).status_code == 403
    assert SupplierSnapshot.objects.exists() and not SupplierSettings.objects.exclude(
        removed_suppliers=None
    )


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [390, 1440])
def test_a_supplier_is_deleted_and_put_back_in_the_browser(
    open_panel: Callable[..., Page], suppliers: Suppliers, width: int
) -> None:
    suppliers.says("kali", 7, 3)
    SupplierSnapshot.objects.update(display_name="Kali Store")
    page = open_panel(DIRECTORY, width=width)
    if width == 390:
        page.locator(".supplier-more summary").click()
    page.locator(f'[data-dir-row] a[href^="{_delete("kali")}"]').click()
    page.get_by_role("button", name="حذف تأمین‌کننده").click()
    page.wait_for_url(f"**{DIRECTORY}")
    assert not SupplierSnapshot.objects.exists()
    page.locator(".supplier-removed summary").click()
    page.get_by_role("button", name="برگرداندن").click()
    page.wait_for_url(f"**{_page('kali')}")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
