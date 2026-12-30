"""A supplier leaves the shop from the panel: with its offers, off its plans, and for good."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.db import connections
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Page

from apps.accounts.models import User
from apps.catalog import supplier_feed, supplier_watch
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
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.catalog.tests.test_plan_follows_supplier import Suppliers, _link, _now
from apps.catalog.tests.test_plan_follows_supplier import order as order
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


def _twin(item: SupplierItem, price: int, **facts: Any) -> SupplierItem:
    """Another offer of the same supplier."""
    twin = SupplierItem.objects.get(pk=item.pk)
    twin.pk, twin.product_id = None, f"twin-{price}"
    twin.price_amount = twin.usd_equivalent_price = price
    for name, value in facts.items():
        setattr(twin, name, value)
    twin.save()
    return twin


@pytest.mark.parametrize("after", [False, True], ids=["nobody after it", "another after it"])
def test_an_offer_that_goes_too_never_moves_the_price(
    panel: Client, suppliers: Suppliers, plan: Plan, after: bool
) -> None:
    """A dearer offer of the same supplier, whose count nobody knows, stands before the one in
    use. Used for a moment while that one goes, it would raise the price for good."""
    used = suppliers.says("kali", 7, 3)
    dear = _twin(used, 20, available=None, stock_status="unknown")
    others = [suppliers.says("rainy", 8, None)] if after else []
    Plan.objects.filter(pk=plan.pk).update(min_profit=1_000_000)
    _link(plan, used, dear, *others)
    twin = PlanSupplierLink.objects.get(supplier_item=dear)
    supplier_watch.move_plan_link(twin.pk, "up")
    assert _now(plan) == (2_030_000, 3, "kali")
    before = plan.sale_price
    panel.post(_delete("kali"))
    assert _now(plan)[0] == (2_320_000 if after else 2_030_000)
    assert plan.sale_price == before


def test_a_sold_out_offer_that_goes_too_closes_no_sale(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    used, other = suppliers.says("kali", 7, 3), suppliers.says("rainy", 8, 5)
    _link(plan, _twin(used, 9, available=0, stock_status="out_of_stock"), used, other)
    PlanSupplierLink.objects.filter(supplier_item=other).update(verified_at=None)
    suppliers.says("rainy", 8, 5, name="ChatGPT Plus 3 months")
    assert _now(plan) == (2_030_000, 3, "kali")
    panel.post(_delete("kali"))
    assert _now(plan)[1] == 3


def test_the_cost_of_an_offer_that_was_never_used_is_not_left_behind(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    used = suppliers.says("kali", 7, 3)
    _link(plan, _twin(used, 20), used)
    assert _now(plan) == (2_030_000, 3, "kali")
    panel.post(_delete("kali"))
    assert _now(plan) == (2_030_000, None, "")


@pytest.mark.parametrize("least_profit", [None, 1_000_000])
def test_the_cost_that_stays_is_that_of_the_offer_in_use(
    panel: Client, suppliers: Suppliers, plan: Plan, least_profit: int | None
) -> None:
    """The offer in use lost its price in the last list, and a dearer one was never used."""
    used = suppliers.says("kali", 7, 3)
    _link(plan, used, _twin(used, 20, available=None, stock_status="unknown"))
    Plan.objects.filter(pk=plan.pk).update(min_profit=least_profit)
    SupplierItem.objects.filter(pk=used.pk).update(price_amount=0, usd_equivalent_price=0)
    assert _now(plan) == (2_030_000, 3, "kali")
    before = plan.sale_price
    panel.post(_delete("kali"))
    assert _now(plan) == (2_030_000, None, "")
    assert plan.sale_price == before


def test_a_cheaper_offer_that_was_never_used_lends_no_cost(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    used = suppliers.says("kali", 8, 3)
    _link(plan, used, _twin(used, 5))
    assert _now(plan) == (2_320_000, 3, "kali")
    panel.post(_delete("kali"))
    assert _now(plan) == (2_320_000, None, "")


def test_a_sold_out_offer_leaves_no_cost_of_its_empty_row(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    """A row that ran out may name any price, and nothing was ever bought at it."""
    used = suppliers.says("kali", 8, 3)
    _link(plan, used, _twin(used, 9, available=0, stock_status="out_of_stock"))
    twin = SupplierItem.objects.get(product_id="twin-9")
    empty = {"id": "twin-9", "name": twin.name, "price": 9, "stock": 0}
    suppliers.lists["kali"] = [
        {"id": "offer-kali", "name": "ChatGPT Plus 1 month", "price": 1, "stock": 0},
        empty,
    ]
    suppliers.read("kali")
    assert _now(plan)[1] == 0
    panel.post(_delete("kali"))
    assert _now(plan) == (2_320_000, None, "")


def test_no_cost_comes_back_from_an_offer_that_goes_as_well(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    """The other supplier waits for a word, so the plan keeps what it has."""
    used, other = suppliers.says("kali", 7, 3), suppliers.says("rainy", 8, 5)
    dear = _twin(used, 20, available=None, stock_status="unknown")
    Plan.objects.filter(pk=plan.pk).update(min_profit=1_000_000)
    _link(plan, dear, used, other)
    PlanSupplierLink.objects.filter(supplier_item=other).update(verified_at=None)
    suppliers.says("rainy", 8, 5, name="ChatGPT Plus 3 months")
    supplier_watch.evaluate_periodic_watch_conditions()
    Plan.objects.filter(pk=plan.pk).update(sale_price=3_500_000, cost_before_stopgap=5_800_000)
    assert _now(plan)[::2] == (2_030_000, "kali")
    panel.post(_delete("kali"))
    assert _now(plan)[0] == 2_030_000
    assert plan.sale_price == 3_500_000


def test_a_supplier_with_no_count_takes_over_and_the_page_says_so(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("kali", 7, 3), suppliers.says("rainy", 11, None))
    asked = _read(panel.get(_delete("kali")))
    assert "از همان می‌گیریم" in asked and "هنوز آماده نیست" not in asked
    panel.post(_delete("kali"))
    assert _now(plan)[0] == 3_190_000


def test_a_supplier_that_ran_out_and_no_longer_says_so_opens_no_sale(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("kali", 7, 0), suppliers.says("rainy", 8, 0))
    suppliers.says("rainy", 8, None)
    assert _now(plan)[1] == 0
    asked = _read(panel.get(_delete("kali")))
    assert "تأمین‌کننده‌ی دیگرش موجودی ندارد" in asked and "از همان می‌گیریم" not in asked
    panel.post(_delete("kali"))
    assert _now(plan)[1] == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("moved", [False, True], ids=["deleted", "moved"])
def test_a_plan_that_goes_meanwhile_does_not_stop_the_delete(
    suppliers: Suppliers, plan: Plan, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """The delete has read which plans it touches and waits for the first of them."""
    used = suppliers.says("kali", 7, 3)
    other = Plan.objects.get(pk=plan.pk)
    other.pk, other.title = None, "another"
    other.save()
    _link(plan, used)
    _link(other, _twin(used, 9))
    elsewhere = Product.objects.get(pk=plan.product_id)
    elsewhere.pk, elsewhere.slug = None, "elsewhere"
    elsewhere.save()
    locked = Product.objects.select_for_update
    done: list[int] = []

    def first(*args: Any, **kwargs: Any) -> Any:
        if not done:
            done.append(1)
            plans = Plan.objects.filter(pk=other.pk)

            def go() -> None:
                plans.update(product=elsewhere) if moved else plans.get().delete()
                connections.close_all()

            with ThreadPoolExecutor(1) as pool:
                pool.submit(go).result(10)
        return locked(*args, **kwargs)

    monkeypatch.setattr(Product.objects, "select_for_update", first)
    assert supplier_feed.delete_supplier("kali")
    assert done and not PlanSupplierLink.objects.exists()


@pytest.mark.parametrize("stopped_already", [False, True])
def test_the_page_and_the_answer_say_which_sale_stops(
    panel: Client, suppliers: Suppliers, plan: Plan, stopped_already: bool
) -> None:
    _link(plan, suppliers.says("kali", 7, 3), suppliers.says("rainy", 8, 0))
    asked = _read(panel.get(_delete("kali")))
    assert "فروخته نمی‌شود، چون تأمین‌کننده‌ی دیگرش موجودی ندارد" in asked
    assert "از همان می‌گیریم" not in asked
    if stopped_already:
        # Its alert goes with the supplier, so the answer is all that is left to say it.
        suppliers.says("kali", 7, 0)
    answer = _read(panel.post(_delete("kali"), follow=True))
    assert _now(plan)[1] == 0
    assert "فروش ۱ پلن متوقف است" in answer and "مشاهده‌ی پلن‌های متوقف" in answer


def test_a_supplier_too_dear_to_take_over_is_said_too(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("kali", 7, 3), suppliers.says("rainy", 20, 5))
    asked = _read(panel.get(_delete("kali")))
    assert "فروخته نمی‌شود، چون قیمت تأمین‌کننده‌ی دیگرش از قیمت فروش بیشتر است" in asked
    assert "فروش ۱ پلن متوقف است" in _read(panel.post(_delete("kali"), follow=True))


def test_a_supplier_that_waits_for_a_word_does_not_take_over(
    panel: Client, suppliers: Suppliers, plan: Plan
) -> None:
    other = suppliers.says("rainy", 8, 5)
    _link(plan, suppliers.says("kali", 7, 3), other)
    PlanSupplierLink.objects.filter(supplier_item=other).update(verified_at=None)
    suppliers.says("rainy", 8, 5, name="ChatGPT Plus 3 months")
    asked = _read(panel.get(_delete("kali")))
    assert "هنوز آماده نیست" in asked and "از همان می‌گیریم" not in asked


def test_a_price_that_was_up_for_a_while_and_stays_is_said(
    panel: Client, suppliers: Suppliers, plan: Plan, order: Callable[..., Any]
) -> None:
    """The site's price does not move, so nobody heard that the plan's own one was gone."""
    Plan.objects.filter(pk=plan.pk).update(min_profit=1_000_000, sale_price=3_100_000)
    _link(plan, suppliers.says("kali", 7, 1), suppliers.says("rainy", 12, 5))
    order(plan)
    supplier_watch.evaluate_periodic_watch_conditions()
    plan.refresh_from_db()
    assert (plan.sale_price, plan.effective_price) == (3_100_000, 4_480_000)
    answer = _read(panel.post(_delete("kali"), follow=True))
    assert "از ۳,۱۰۰,۰۰۰ تومان به ۴,۴۸۰,۰۰۰ تومان" in answer
    [line] = LogEntry.objects.filter(content_type__model="plan", object_id=str(plan.pk))
    assert "۳,۱۰۰,۰۰۰" in line.get_change_message()


def test_a_name_used_again_is_a_supplier_like_any_other(
    panel: Client, suppliers: Suppliers, settings: Any
) -> None:
    suppliers.says("kali", 7, 3)
    panel.post(_delete("kali"))
    connections, settings.SUPPLIER_CONNECTIONS = settings.SUPPLIER_CONNECTIONS, {}
    assert supplier_feed.create_supplier(display_name="Kali", kind="website").key == "kali"
    settings.SUPPLIER_CONNECTIONS = connections
    assert supplier_feed.list_configured_keys() == ["kali"]
    assert not panel.get(DIRECTORY).context["removed_suppliers"]


def test_with_every_supplier_deleted_there_is_nothing_to_refresh(
    panel: Client, suppliers: Suppliers
) -> None:
    suppliers.says("kali", 7, 3)
    panel.post(_delete("kali"))
    offers = panel.get(reverse("admin:catalog_product_supplier_offers"))
    assert offers.context["configured_count"] == 0
    assert "آدرس و کلید" not in _read(panel.get(DIRECTORY))


@pytest.mark.django_db(transaction=True)
def test_a_delete_waits_for_a_check_that_writes_an_alert(
    suppliers: Suppliers, plan: Plan, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The alert of a sale that stops points at the supplier's row, which the delete holds."""
    _link(plan, suppliers.says("kali", 7, 3))
    SupplierItem.objects.update(available=0, stock_status="out_of_stock")
    entered, release = threading.Event(), threading.Event()
    settle = supplier_watch._settle_locked

    def slowly(*args: Any, **kwargs: Any) -> int:
        entered.set()
        release.wait(10)
        return settle(*args, **kwargs)

    monkeypatch.setattr(supplier_watch, "_settle_locked", slowly)

    def run(work: Callable[[], Any]) -> Any:
        try:
            return work()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        check = pool.submit(run, supplier_watch.evaluate_periodic_watch_conditions)
        assert entered.wait(10)
        delete = pool.submit(run, lambda: supplier_feed.delete_supplier("kali"))
        time.sleep(0.5)  # The delete has its supplier and waits for the product.
        release.set()
        assert check.result(15) and delete.result(15)
    assert not SupplierSnapshot.objects.exists()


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
