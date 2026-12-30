"""A plan is sold from its suppliers: their cost, their stock, the next one when one runs out.

The suppliers here are made up, and everything else is real: a list is queued, read, saved and
settled by the code that does it in the shop, and a customer orders through checkout.
"""

from __future__ import annotations

import json
import random
import re
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import time_machine
from cryptography.fernet import Fernet
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.cart import services as cart_services
from apps.catalog import supplier_feed, supplier_queue, supplier_watch, supplier_watch_admin
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    PlanWatchState,
    Product,
    SupplierAlert,
    SupplierItem,
    SupplierRefreshJob,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.catalog.supplier_adapters import UpstreamResponse
from apps.catalog.tests.test_supplier_watch import _make_plan
from apps.core import telegram
from apps.core.admin_site import PASSWORD_BACKEND
from apps.orders import services as order_services
from apps.orders.models import DiscountCode, Order, OrderItem
from apps.orders.services import DeliveryLine, OrderLine
from apps.payments.services import record_manual_payment

RATE = 290_000


class Suppliers:
    """Suppliers whose lists a test edits, read by the shop's own refresh."""

    def __init__(self, settings: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.settings = settings
        settings.SUPPLIER_CONNECTIONS = {}
        self.lists: dict[str, list[dict[str, Any]] | UpstreamResponse] = {}
        monkeypatch.setattr(supplier_feed, "fetch_upstream_products", self._answer)

    def _answer(self, *, url: str, **_kwargs: Any) -> UpstreamResponse:
        answer = self.lists[url.rsplit("/", 1)[1]]
        if isinstance(answer, UpstreamResponse):
            return answer
        return UpstreamResponse(status=200, body=json.dumps({"products": answer}).encode())

    def says(self, key: str, price: float, stock: int | None, **extra: Any) -> SupplierItem:
        """The supplier's next list, read at once: this one offer at this price and stock."""
        self.settings.SUPPLIER_CONNECTIONS = {
            **self.settings.SUPPLIER_CONNECTIONS,
            key: {
                "adapter": "flat_catalog_v1",
                "products_url": f"https://supplier.example/{key}",
                "api_key": f"key-of-{key}",
            },
        }
        offer = {"id": f"offer-{key}", "name": "ChatGPT Plus 1 month", "price": price, **extra}
        self.lists[key] = [offer if stock is None else {**offer, "stock": stock}]
        self.read(key)
        return SupplierItem.objects.get(supplier__key=key, product_id=offer["id"])

    def mumbles(self, key: str) -> None:
        """The next list has the offer, and in its row a price nobody can read."""
        name = "ChatGPT Plus 1 month"
        self.lists[key] = [
            {"id": f"offer-{key}", "name": name, "price": "ask us"},
            {"id": "another", "name": "Something else", "price": 3, "stock": 9},
        ]
        self.read(key)

    def fails(self, key: str, code: str = "timeout") -> None:
        self.lists[key] = UpstreamResponse(error_code=code)
        self.read(key)

    @staticmethod
    def read(key: str) -> None:
        SupplierSnapshot.objects.filter(key=key).update(
            last_attempted_at=None, retry_after_until=None
        )
        supplier_feed.run_supplier_refresh_job(supplier_feed.enqueue_supplier_refresh(key).pk)


@pytest.fixture
def suppliers(db: Any, settings: Any, monkeypatch: pytest.MonkeyPatch) -> Suppliers:
    settings.FIELD_ENCRYPTION_KEY = Fernet.generate_key().decode()
    settings.FIELD_ENCRYPTION_KEY_FALLBACKS = []
    supplier_feed.save_shared_usdt_rate(RATE)
    return Suppliers(settings, monkeypatch)


@pytest.fixture
def plan(suppliers: Suppliers) -> Plan:
    return _make_plan(cost_price=2_088_000, sale_price=3_500_000)


@pytest.fixture
def order(suppliers: Suppliers) -> Callable[..., OrderItem]:
    numbers = iter(range(10, 99))

    def place(plan: Plan, quantity: int = 1) -> OrderItem:
        buyer = User.objects.create_user(phone=f"+9891200000{next(numbers)}")
        line = OrderLine(plan=Plan.objects.get(pk=plan.pk), quantity=quantity)
        placed = order_services.place_order(user=buyer, lines=[line], email="buyer@gmail.com")
        return placed.items.first()

    return place


@pytest.fixture
def operator(suppliers: Suppliers) -> User:
    return User.objects.create_superuser(phone="+989120000009")


@pytest.fixture
def clock(suppliers: Suppliers) -> Iterator[time_machine.Coordinates]:
    with time_machine.travel(datetime(2027, 1, 1, 9, tzinfo=UTC), tick=False) as moved:
        yield moved


def _pay(item: OrderItem, operator: User) -> None:
    record_manual_payment(
        order_id=item.order_id,
        actor=operator,
        amount=item.order.total_amount,
        bank_ref=f"bank-{item.pk}",
    )


def _deliver(item: OrderItem, operator: User) -> None:
    """The operator buys the unit and sends it, with the payment recorded before."""
    item.refresh_from_db()
    if item.paid_at is None:
        _pay(item, operator)
    order_services.deliver_item(
        order_id=item.order_id,
        item_id=item.pk,
        actor=operator,
        expected_event_id=item.events.latest("pk").pk,
        lines=[DeliveryLine("Code", "made-up")],
        note="",
        expires_at=None,
        actual_cost=Decimal(1),
    )


def _replace(item: OrderItem, operator: User) -> None:
    """The customer's one does not work, so the operator buys and sends another."""
    of_item = {"order_id": item.order_id, "item_id": item.pk, "actor": operator}
    order_services.open_claim(
        **of_item,
        expected_event_id=item.events.latest("pk").pk,
        note="It does not work.",
        reason="details_failed",
    )
    order_services.replace_delivery(
        **of_item,
        expected_event_id=item.events.latest("pk").pk,
        lines=[DeliveryLine("Code", "another")],
        note="",
        expires_at=None,
        extra_cost=Decimal(1),
    )


def _link(plan: Plan, *offers: SupplierItem) -> list[PlanSupplierLink]:
    return [supplier_watch.add_plan_link(plan.pk, offer.pk) for offer in offers]


def _now(plan: Plan) -> tuple[int, int | None, str]:
    """The cost of a plan, what its supplier has left, and who that is."""
    plan.refresh_from_db()
    state = PlanWatchState.objects.select_related("current_link__supplier_item__supplier").get(
        plan=plan
    )
    used = state.current_link
    return (
        int(plan.cost_price),
        plan.supplier_stock,
        used.supplier_item.supplier.key if used else "",
    )


def _state(plan: Plan) -> str:
    return PlanWatchState.objects.get(plan=plan).supply_state


def _check(at: timedelta = timedelta()) -> int:
    """The check that runs once a minute."""
    return supplier_watch.evaluate_periodic_watch_conditions(now=timezone.now() + at)


def _expire(item: OrderItem) -> None:
    """A day has gone by and the customer has not paid."""
    Order.objects.filter(pk=item.order_id).update(
        created_at=timezone.now() - timedelta(hours=25), unpaid_expires_at=timezone.now()
    )
    assert order_services.expire_unpaid_orders() == 1


def test_linking_a_supplier_gives_the_plan_its_cost_and_stock_at_once(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 7.25, 52))
    assert _now(plan) == (2_102_500, 52, "main")
    assert plan.sale_price == 3_500_000, "what a customer pays is the operator's"
    assert _state(plan) == supplier_watch.FROM_THE_FIRST
    assert not SupplierAlert.objects.exists(), "nobody is told of what they did themselves"


def test_a_new_price_of_the_supplier_is_the_new_cost(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("main", 7.25, 52))
    suppliers.says("main", 7.3, 50)
    assert _now(plan) == (2_117_000, 50, "main")
    assert not SupplierAlert.objects.exists(), "less than the 3% the operator is told of"
    suppliers.says("main", 8, 50)
    assert _now(plan) == (2_320_000, 50, "main")
    hike = SupplierAlert.objects.get()
    assert hike.kind == SupplierAlert.Kind.PRICE_HIKE
    assert "۲,۳۲۰,۰۰۰ تومان" in hike.body_html and "۱,۱۸۰,۰۰۰ تومان" in hike.body_html
    assert plan.sale_price == 3_500_000


def test_the_next_supplier_takes_over_with_its_own_cost_and_gives_way_again(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 9, 4))
    assert _now(plan) == (2_030_000, 5, "main")

    suppliers.says("main", 7, 0)
    assert _now(plan) == (2_610_000, 4, "spare")
    assert _state(plan) == supplier_watch.FROM_A_BACKUP
    alert = SupplierAlert.objects.get()
    assert alert.silent and alert.title.startswith("رفتن به تأمین‌کننده‌ی جایگزین")
    assert order(plan).cost_snapshot == 2_610_000, "an order keeps the cost it was sold at"

    suppliers.says("main", 7, 3)
    assert _now(plan)[2] == "main"
    assert _state(plan) == supplier_watch.FROM_THE_FIRST
    back = SupplierAlert.objects.latest("pk")
    assert back.title.startswith("بازگشت به تأمین‌کننده‌ی اصلی")
    assert not SupplierAlert.objects.filter(acknowledged_at=None).exists(), "nothing left to do"


def test_with_no_supplier_left_nobody_can_buy_it_until_one_returns(
    suppliers: Suppliers, plan: Plan, client: Client, order: Callable[..., OrderItem]
) -> None:
    _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 9, 4))
    page = plan.product.get_absolute_url()
    assert client.get(page).context["available_plans"] == [plan]

    suppliers.says("main", 7, 0)
    suppliers.says("spare", 9, 0)
    assert _now(plan) == (2_030_000, 0, "main")
    assert _state(plan) == supplier_watch.OUT_OF_STOCK
    assert plan.is_available and not plan.is_in_stock, "the operator's own switch is not touched"
    assert client.get(page).context["available_plans"] == []
    with pytest.raises(ValidationError, match="فعلاً موجود نیست"):
        order(plan)
    alert = SupplierAlert.objects.latest("pk")
    assert alert.kind == SupplierAlert.Kind.ALL_SUPPLY_OOS and not alert.silent

    suppliers.says("spare", 9, 1)
    assert _now(plan) == (2_610_000, 1, "spare")
    assert SupplierAlert.objects.latest("pk").title.startswith("فروش دوباره شروع شد")
    assert client.get(page).context["available_plans"] == [plan]
    order(plan)
    with pytest.raises(ValidationError):
        order(plan)


def test_an_offer_taken_off_the_list_is_one_that_ran_out(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 9, 4))
    suppliers.lists["main"] = [{"id": "another", "name": "Another", "price": 1, "stock": 9}]
    suppliers.read("main")
    assert _now(plan) == (2_610_000, 4, "spare")


@pytest.mark.parametrize("has_count", [True, False])
def test_an_offer_that_ran_out_stops_the_sale_whatever_else_its_title_says(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem], has_count: bool
) -> None:
    offer = suppliers.says("main", 7, 5)
    _link(plan, offer)
    if not has_count:
        SupplierItem.objects.filter(pk=offer.pk).update(stock_status="manual", available=None)
        _check()
    # Read as an offer of two days, which on its own would only wait for the operator's word.
    suppliers.says("main", 1, 0, name="ChatGPT Plus - restock in 2 days")
    assert (_now(plan), _state(plan)) == ((2_030_000, 0, ""), supplier_watch.OUT_OF_STOCK)
    stopped = SupplierAlert.objects.get()
    assert stopped.kind == SupplierAlert.Kind.ALL_SUPPLY_OOS and not stopped.silent
    assert "این پیشنهاد الان ناموجود است" in stopped.body_html
    with pytest.raises(ValidationError, match="موجود نیست"):
        order(plan)
    suppliers.says("main", 7, 3)
    assert _now(plan) == (2_030_000, 3, "main")
    assert SupplierAlert.objects.latest("pk").title.startswith("فروش دوباره شروع شد")


def test_an_offer_the_operator_never_took_stops_nothing(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("main", 7, 0, name="ChatGPT Plus 3 months"))
    assert (_now(plan), _state(plan)) == ((2_088_000, None, ""), supplier_watch.UNDECIDED)
    assert plan.is_in_stock


@pytest.mark.parametrize("code", ["timeout", "upstream_error", "invalid_payload", "auth_failed"])
def test_a_list_that_cannot_be_read_changes_nothing(
    suppliers: Suppliers, plan: Plan, code: str
) -> None:
    _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 9, 4))
    before = _now(plan)
    suppliers.fails("main", code)
    _check(timedelta(hours=5))
    assert _now(plan) == before
    assert _state(plan) == supplier_watch.FROM_THE_FIRST


def test_a_supplier_that_fails_for_six_hours_gives_way_to_one_that_answers(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 9, 4))
    suppliers.fails("main")
    _check(timedelta(hours=7))
    assert _now(plan) == (2_610_000, 4, "spare")
    suppliers.fails("spare")
    _check(timedelta(hours=7))
    assert _now(plan) == (2_030_000, 5, "main"), "with nobody answering, the operator's order"
    suppliers.says("main", 7.5, 5)
    assert _now(plan) == (2_175_000, 5, "main")


def test_a_night_with_the_program_off_changes_nothing(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 9, 4))
    assert _check(timedelta(hours=12)) == 0
    assert _now(plan) == (2_030_000, 5, "main")
    suppliers.settings.SUPPLIER_CONNECTIONS.pop("main")
    _check(timedelta(hours=12))
    assert _now(plan)[2] == "spare", "a supplier without a connection is never read again"


def test_a_supplier_that_wants_a_day_without_questions_is_asked_again_within_the_hour(
    suppliers: Suppliers, plan: Plan
) -> None:
    """A day with the old price could be a day of sales at a loss."""
    _link(plan, suppliers.says("main", 7, 5))
    suppliers.lists["main"] = UpstreamResponse(
        status=429, error_code="rate_limited", retry_after="86400"
    )
    suppliers.read("main")
    rows = SupplierSnapshot.objects.filter(key="main")
    row = rows.get()
    assert row.retry_after_until == row.last_error_at + timedelta(hours=1)

    def refused(ago: timedelta) -> None:
        at = timezone.now() - ago
        rows.update(
            last_attempted_at=at, last_error_at=at, retry_after_until=at + timedelta(hours=1)
        )

    # The owner has a reason to ask, and waits a minute. The clock waits for the hour.
    refused(timedelta(seconds=30))
    for ask in (supplier_feed.enqueue_supplier_refresh, supplier_feed.refresh_snapshot):
        with pytest.raises(supplier_feed.SupplierRateLimitError) as wait:
            ask(key="main")
        assert 20 <= (wait.value.wait_seconds or 0) <= 30
    refused(timedelta(minutes=59))
    assert supplier_watch.enqueue_due_linked_refreshes() == []
    assert supplier_feed.enqueue_supplier_refresh("main").status == "queued"
    rows.update(refresh_token="")
    refused(timedelta(minutes=61))
    assert len(supplier_watch.enqueue_due_linked_refreshes()) == 1


@pytest.mark.parametrize("failures", [1, 3])
def test_the_operator_hears_once_that_a_list_has_grown_old(
    suppliers: Suppliers, plan: Plan, failures: int
) -> None:
    def kinds() -> list[str]:
        alerts = SupplierAlert.objects.filter(plan=None).order_by("pk")
        return list(alerts.values_list("kind", flat=True))

    _link(plan, suppliers.says("main", 7, 5))
    for _ in range(failures):
        suppliers.fails("main")
    before = kinds()
    assert _check(timedelta(hours=5, minutes=59)) == 0
    assert _check(timedelta(hours=6, minutes=1)) == 1
    assert _check(timedelta(hours=9)) == 0
    told = SupplierAlert.objects.latest("pk")
    assert kinds() == [*before, "supplier_stale"]
    assert (told.severity, told.silent) == ("urgent", False)
    assert supplier_feed.error_message("timeout") in told.body_html
    suppliers.says("main", 7, 5)
    assert kinds() == [*before, "supplier_stale", "supplier_recovered"]
    assert _check(timedelta(hours=9)) == 0, "nobody asked since, and that is no failure"


def test_a_read_that_takes_too_long_counts_as_a_failure(
    suppliers: Suppliers, plan: Plan, monkeypatch: pytest.MonkeyPatch
) -> None:
    _link(plan, suppliers.says("main", 7, 5))
    in_time = supplier_feed.fetch_upstream_products

    def too_long(**asked: Any) -> UpstreamResponse:
        SupplierSnapshot.objects.update(refresh_expires_at=timezone.now())
        return in_time(**asked)

    monkeypatch.setattr(supplier_feed, "fetch_upstream_products", too_long)
    kinds = SupplierAlert.objects.filter(plan=None).values_list("kind", flat=True)
    for failures, told in ((1, []), (2, ["supplier_unverified"]), (3, ["supplier_unverified"])):
        suppliers.read("main")
        row = SupplierSnapshot.objects.get(key="main")
        assert (row.last_error_code, row.consecutive_failures) == ("claim_expired", failures)
        assert list(kinds.all()) == told


def test_a_supplier_missing_from_the_servers_settings_is_told_too(
    suppliers: Suppliers, plan: Plan, clock: time_machine.Coordinates
) -> None:
    """Nobody asks it any more, so no read ever fails."""
    _link(plan, suppliers.says("main", 7, 5))
    suppliers.settings.SUPPLIER_CONNECTIONS = {}
    for hours in (5, 2, 24):
        clock.shift(timedelta(hours=hours))
        supplier_queue.run_supplier_watch_tick.call_local()
    told = SupplierAlert.objects.get()
    assert (told.kind, told.severity, told.silent) == ("supplier_stale", "urgent", False)
    assert supplier_feed.error_message("not_configured") in told.body_html
    assert _now(plan) == (2_030_000, 5, "main"), "not knowing is not running out"
    suppliers.says("main", 7, 4)
    assert SupplierAlert.objects.latest("pk").kind == "supplier_recovered"


def test_stock_nobody_knows_leaves_the_sale_as_it_was(suppliers: Suppliers, plan: Plan) -> None:
    main = suppliers.says("main", 7, 5)
    _link(plan, main)
    SupplierItem.objects.filter(pk=main.pk).update(stock_status="unknown", available=None)
    _check()
    assert _now(plan) == (2_030_000, 5, "main")
    assert _state(plan) == supplier_watch.UNDECIDED
    assert SupplierAlert.objects.get().title.startswith("وضعیت تأمین مشخص نیست")


def test_what_had_run_out_is_still_out_when_its_row_cannot_be_read(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 8, 5))
    suppliers.says("main", 7, 0)
    suppliers.mumbles("main")
    assert _now(plan) == (2_320_000, 5, "spare")
    suppliers.says("spare", 8, 0)
    assert (_now(plan)[1], _state(plan)) == (0, supplier_watch.OUT_OF_STOCK)
    for _ in range(2):
        suppliers.mumbles("spare")
        suppliers.says("spare", 8, 0)
    assert SupplierAlert.objects.filter(kind=SupplierAlert.Kind.ALL_SUPPLY_OOS).count() == 1
    assert _now(plan)[1] == 0
    suppliers.says("main", 7, 3)
    assert _now(plan) == (2_030_000, 3, "main")


def test_a_stock_nobody_knows_is_asked_last_and_moves_no_plan(
    suppliers: Suppliers, plan: Plan
) -> None:
    main, spare = suppliers.says("main", 7, 5), suppliers.says("spare", 8, 9)
    _link(plan, main, spare)
    # One that has it comes before one that does not say, be it the one in use.
    SupplierItem.objects.filter(pk=main.pk).update(stock_status="unknown", available=None)
    _check()
    assert _now(plan) == (2_320_000, 9, "spare")
    # While nobody says, the plan stays where it is, with the cost it has.
    SupplierItem.objects.filter(pk=spare.pk).update(stock_status="unknown", available=None)
    _check()
    assert _now(plan) == (2_320_000, 9, "spare")


def test_a_stock_larger_than_the_column_is_cut_to_what_it_holds(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 7, 37_374))
    assert _now(plan) == (2_030_000, 32_000, "main")


@pytest.mark.parametrize(
    ("last", "is_loud", "says"),
    [
        (0, True, "فروش این پلن متوقف است"),
        (2, False, "فقط ۲ عدد دیگر از این پلن فروخته می‌شود"),
        (None, False, "موجودی این پلن در سایت عوض نمی‌شود"),
    ],
)
def test_an_unclear_stock_says_what_becomes_of_the_sale(
    suppliers: Suppliers, plan: Plan, last: int | None, is_loud: bool, says: str
) -> None:
    offer = suppliers.says("main", 7, 5)
    _link(plan, offer)
    Plan.objects.filter(pk=plan.pk).update(supplier_stock=last)
    PlanWatchState.objects.filter(pk=plan.pk).update(supplier_total=last)
    SupplierItem.objects.filter(pk=offer.pk).update(stock_status="unknown", available=None)
    _check()
    told = SupplierAlert.objects.get()
    assert says in told.body_html
    assert (told.severity == SupplierAlert.Severity.URGENT, not told.silent) == (is_loud, is_loud)
    sentence, _tone = supplier_watch_admin.outcome(plan.pk)
    assert ("فعلاً فروش پلن متوقف است" in sentence) == (last == 0)


def test_without_a_count_the_sale_goes_on_but_never_at_a_loss(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    _link(plan, suppliers.says("main", 7, 5), suppliers.says("dear", 15, 4))
    suppliers.says("main", 7, None)
    assert _now(plan) == (2_030_000, 5, "main"), "a dear backup is no reason to stop"
    assert _state(plan) == supplier_watch.UNDECIDED
    assert SupplierAlert.objects.get().silent, "there is nothing to do about it"
    suppliers.says("main", 14, None)
    assert _now(plan) == (4_060_000, 0, "main")
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS
    with pytest.raises(ValidationError):
        order(plan)
    suppliers.says("main", 7, None)
    # The price had stopped it, and nobody has said since that the last number is wrong.
    assert _now(plan) == (2_030_000, 5, "main")
    assert order(plan).cost_snapshot == 2_030_000


def test_without_a_number_ever_a_loss_ends_as_it_began(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("main", 7, None))
    before = _now(plan)
    suppliers.says("main", 14, None)
    assert _now(plan) == (4_060_000, 0, "main")
    suppliers.says("main", 7, None)
    assert _now(plan) == before == (2_030_000, None, "main")


def test_a_loss_does_not_put_a_sold_out_plan_back_on_sale(
    suppliers: Suppliers, plan: Plan, panel: Client
) -> None:
    """The supplier had said none are left. A dear backup or a wrong rate then stopped the plan
    for a loss as well, and once that ended nobody remembered the first reason."""
    _link(plan, suppliers.says("main", 7, 2), suppliers.says("dear", 15, 9))
    suppliers.says("main", 7, 0)
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS and _now(plan)[1] == 0
    _check()  # by now the dear one counts as the supplier in use
    suppliers.says("main", 7, None)
    assert _now(plan)[1] == 0, "not knowing starts no sale"
    _save_rates(panel, usdt_rate="600000", confirmed_usdt_rate="600000")
    told, _ = _save_rates(panel, usdt_rate="290000", confirmed_usdt_rate="290000")
    assert len(told) == 1 and _now(plan)[1] == 0, "the page claims no sale that did not start"
    suppliers.says("main", 7, 3)
    assert _now(plan) == (2_030_000, 3, "main")


def test_a_smaller_count_during_a_loss_is_remembered(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem], operator: User
) -> None:
    _link(plan, suppliers.says("main", 7, 5))
    for _ in range(2):
        _pay(order(plan), operator)
    # Three on the list, and two of them are for the orders that wait.
    suppliers.says("main", 14, 3)
    assert _now(plan)[1] == 0 and _state(plan) == supplier_watch.STOPPED_FOR_LOSS
    suppliers.says("main", 7, None)
    assert _now(plan) == (2_030_000, 1, "main")


def test_a_count_first_given_during_a_loss_is_remembered(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("main", 14, 1))
    assert _now(plan)[1] == 0 and _state(plan) == supplier_watch.STOPPED_FOR_LOSS
    suppliers.says("main", 7, None)
    assert _now(plan) == (2_030_000, 1, "main")


def test_the_count_of_a_dearer_spare_does_not_limit_a_supplier_that_gives_none(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 7, None), suppliers.says("spare", 15, 1))
    suppliers.says("main", 16, None)
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS
    _check()  # by now the spare counts as the supplier in use
    suppliers.says("main", 7, None)
    assert _now(plan) == (2_030_000, None, "main")


def test_an_empty_spare_does_not_keep_a_plan_closed_after_a_loss(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 7, None), suppliers.says("spare", 8, 0))
    assert _now(plan) == (2_030_000, None, "main")
    suppliers.says("main", 14, None)
    assert _now(plan)[1] == 0
    suppliers.says("main", 7, None)
    assert _now(plan) == (2_030_000, None, "main")


def test_an_offer_that_became_another_product_is_shown_to_the_operator(
    suppliers: Suppliers, plan: Plan, panel: Client
) -> None:
    def waiting() -> Any:
        return panel.get(
            reverse("admin:catalog_product_supplier_watch"), {"filter": "waiting"}
        ).context["plan_rows"]

    (link,) = _link(plan, suppliers.says("main", 7, 5))
    suppliers.says("main", 7, 5, name="ChatGPT Plus 1 month, new accounts")
    assert not SupplierAlert.objects.exists() and not waiting(), "it is still the same product"
    for _ in range(2):
        suppliers.says("main", 7, 5, name="Canva Pro 1 month")
    assert _now(plan) == (2_030_000, 5, "main"), "a new name stops no sale"
    told = SupplierAlert.objects.get()
    assert told.kind == SupplierAlert.Kind.VERIFICATION_INVALIDATED and told.silent
    assert "Canva Pro 1 month" in told.body_html and "main" in told.body_html
    assert told.acknowledged_at is None
    (row,) = waiting()
    said = "نام محصول شما در عنوانش نیست"
    assert row["plan"] == plan and any(said in issue["text"] for issue in row["issues"])
    page = panel.get(reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk]))
    (step,) = page.context["decisions"]
    assert said in step["text"] and step["href"] == f"#link-{link.pk}"
    # The operator's word settles it, until the offer changes again.
    supplier_watch.verify_plan_link(link.pk, user=None)
    suppliers.says("main", 7, 5, name="Canva Pro 1 month")
    told.refresh_from_db()
    assert told.acknowledged_at is not None and not waiting()
    assert SupplierAlert.objects.count() == 1
    suppliers.says("main", 7, 5, name="Netflix 1 month")
    supplier_watch.remove_plan_link(link.pk)
    assert not SupplierAlert.objects.filter(acknowledged_at=None).exists()


def test_a_price_nobody_can_count_is_told_and_later_moves_are_too(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 5, 5))
    suppliers.says("main", 0, 5)
    assert _now(plan) == (1_450_000, 5, "main"), "a zero is a mistake in a list, not a gift"
    uncounted = SupplierAlert.objects.get()
    assert uncounted.title.startswith("قیمت تأمین معلوم نیست") and not uncounted.silent
    suppliers.says("main", 5, 5)
    uncounted.refresh_from_db()
    assert uncounted.acknowledged_at is not None, "the price is there again"
    suppliers.says("main", 11, 5)
    assert _now(plan) == (3_190_000, 5, "main")
    assert SupplierAlert.objects.filter(kind=SupplierAlert.Kind.PRICE_HIKE).count() == 1


def test_the_moves_of_a_price_are_told_in_its_new_currency_too(
    suppliers: Suppliers, plan: Plan
) -> None:
    supplier_feed.save_shared_usdt_rate(RATE, other_rates={"RUB": Decimal(80)})
    _link(plan, suppliers.says("main", 5, 5))
    suppliers.says("main", 410, 5, currency="RUB")
    assert _now(plan) == (1_486_250, 5, "main")
    assert not SupplierAlert.objects.exists(), "410 rubles are not 82 times 5 dollars"
    suppliers.says("main", 600, 5, currency="RUB")
    assert _now(plan) == (2_175_000, 5, "main")
    assert SupplierAlert.objects.get().kind == SupplierAlert.Kind.PRICE_HIKE


def test_a_price_that_cannot_be_counted_starts_no_sale(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("main", 7, 5))
    suppliers.says("main", 14, 5)
    suppliers.says("main", 0, 5)
    assert (_state(plan), _now(plan)[:2]) == (supplier_watch.STOPPED_FOR_LOSS, (4_060_000, 0))
    supplier_feed.save_shared_usdt_rate(None)
    assert (_state(plan), _now(plan)[:2]) == (supplier_watch.STOPPED_FOR_LOSS, (4_060_000, 0))
    supplier_feed.save_shared_usdt_rate(RATE)
    suppliers.says("main", 8, 5)
    assert _now(plan) == (2_320_000, 5, "main")


def test_a_sale_stopped_for_its_price_waits_for_a_price_that_is_fine(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 14, 5))
    assert (_state(plan), _now(plan)[1]) == (supplier_watch.STOPPED_FOR_LOSS, 0)
    # The supplier sells another length under the same number now, so nothing here fits any more.
    suppliers.says("main", 14, 5, name="ChatGPT Plus 3 months")
    assert _state(plan) == supplier_watch.UNDECIDED
    plan.refresh_from_db()
    assert not plan.is_in_stock


def test_a_sale_that_stands_still_is_not_said_to_have_stopped_again(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 7, 5))
    for price, stock in ((7, 0), (14, 5), (14, 0)):
        suppliers.says("main", price, stock)
    told = [
        (alert.title.partition(":")[0], alert.silent)
        for alert in SupplierAlert.objects.order_by("pk")
    ]
    assert told == [
        ("فروش متوقف شد، چون هیچ تأمین‌کننده‌ای موجودی ندارد", False),
        # The operator can do something about a price, and nothing about an empty stock.
        ("فروش همچنان متوقف است، چون ضرر می‌دهد", False),
        ("فروش همچنان متوقف است، چون هیچ تأمین‌کننده‌ای موجودی ندارد", True),
    ]


@pytest.mark.parametrize("seed", range(3))
def test_a_check_with_nothing_new_changes_nothing(
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    operator: User,
    seed: int,
) -> None:
    """The choice looks at the last one, so a mistake in it goes back and forth every minute.
    Whatever it chooses, nobody buys below the last cost without the operator's word."""
    pick = random.Random(seed)  # noqa: S311
    offers = [suppliers.says(key, 7, 5) for key in ("one", "two", "three")]
    _link(plan, *offers)
    seen = set()
    for _world in range(50):
        supplier_feed.save_shared_usdt_rate(pick.choice([RATE, RATE, RATE, None]))
        for offer in offers:
            price = pick.choice([7, 9, 14, 0, None])
            stock = pick.choice([0, 1, 5, None])
            SupplierItem.objects.filter(pk=offer.pk).update(
                price_amount=price or 0,
                usd_equivalent_price=price,
                stock_status={0: "out_of_stock", None: pick.choice(["unknown", "manual"])}.get(
                    stock, "in_stock"
                ),
                available=stock,
                duration_days=pick.choice([30, 30, 30, 90]),
            )
            is_silent = pick.random() < 0.2
            SupplierSnapshot.objects.filter(pk=offer.supplier_id).update(
                fetched_at=timezone.now() - timedelta(hours=7 if is_silent else 0),
                last_error_code="timeout" if is_silent else "",
            )
        _check()
        plan.refresh_from_db()
        if plan.is_in_stock and pick.random() < 0.5:
            item = order(plan)
            if pick.random() < 0.5:
                _deliver(item, operator)
            _check()
        settled = _now(plan), _state(plan), SupplierAlert.objects.count()
        seen.add(settled[1])
        _check()
        _check()
        assert (_now(plan), _state(plan), SupplierAlert.objects.count()) == settled
        plan.refresh_from_db()
        assert not plan.is_in_stock or plan.cost_price <= plan.sale_price
    assert len(seen) == 5, "every state was met"


def test_an_offer_whose_price_cannot_be_counted_is_the_last_resort(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 9, 4))
    suppliers.says("main", 0, 5)
    assert _now(plan) == (2_610_000, 4, "spare")
    assert "تأمین‌کننده‌ی اصلی به تومان حساب نمی‌شود" in SupplierAlert.objects.get().body_html
    suppliers.says("spare", 9, 0)
    assert _now(plan) == (2_030_000, 5, "main"), "a sale is not stopped for it"
    told = SupplierAlert.objects.latest("pk")
    assert "سود هر فروش معلوم نیست" in told.body_html
    assert not told.silent and told.acknowledged_at is None


@pytest.mark.parametrize(
    "off", [{"is_available": False}, {"product__status": Product.Status.UNAVAILABLE}]
)
def test_no_alert_tells_of_a_sale_the_operator_has_closed(
    suppliers: Suppliers, plan: Plan, off: dict[str, Any]
) -> None:
    _link(plan, suppliers.says("main", 7, 1))
    if "is_available" in off:
        Plan.objects.filter(pk=plan.pk).update(**off)
    else:
        Product.objects.filter(pk=plan.product_id).update(status=off["product__status"])
    suppliers.says("main", 7, 0)
    assert not SupplierAlert.objects.exists(), "nothing was on sale that could stop"
    suppliers.says("main", 7, 3)
    assert SupplierAlert.objects.get().title.startswith("بازگشت به تأمین‌کننده‌ی اصلی")


def test_a_plan_switched_off_asks_nothing_of_the_operator(
    client: Client, suppliers: Suppliers, plan: Plan
) -> None:
    from apps.catalog.supplier_watch_admin import linked_plan_rows

    def problems() -> set[str]:
        [row] = linked_plan_rows(supplier_watch.get_watch_settings(), timezone.now())
        return set(row["problems"])

    _link(plan, suppliers.says("main", 7, 0))
    assert "stopped" in problems()
    Product.objects.filter(pk=plan.product_id).update(status=Product.Status.DRAFT)
    assert "stopped" not in problems(), "a draft is not on sale"
    Product.objects.filter(pk=plan.product_id).update(status=Product.Status.ACTIVE)
    Plan.objects.filter(pk=plan.pk).update(is_available=False)
    assert problems() == set()

    suppliers.says("main", 7, 3)
    SupplierAlert.objects.all().delete()
    suppliers.says("main", 9, 3)
    assert not SupplierAlert.objects.exists(), "its price is no news"
    Plan.objects.filter(pk=plan.pk).update(is_available=True)
    suppliers.says("main", 9.1, 3)
    assert SupplierAlert.objects.get().kind == SupplierAlert.Kind.PRICE_HIKE


def test_an_alert_on_an_unclear_supply_goes_away_with_its_reason(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 7, 5))
    suppliers.lists["main"][0]["name"] = "ChatGPT Plus 3 months"  # type: ignore[index]
    suppliers.read("main")
    asked = SupplierAlert.objects.get()
    assert not asked.silent and asked.acknowledged_at is None, "it waits for the operator's word"
    supplier_watch.verify_plan_link(
        PlanSupplierLink.objects.get(plan=plan).pk,
        user=User.objects.create_superuser(phone="+989120000001"),
    )
    assert _state(plan) == supplier_watch.FROM_THE_FIRST
    assert not SupplierAlert.objects.filter(acknowledged_at=None).exists()


def test_a_supplier_dearer_than_the_price_is_passed_over_and_alone_stops_the_sale(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    main, spare = suppliers.says("main", 7, 5), suppliers.says("spare", 9, 4)
    _link(plan, main, spare)
    suppliers.says("main", 13, 5)  # 3,770,000 against a price of 3,500,000
    assert _now(plan) == (2_610_000, 4, "spare")

    suppliers.says("spare", 14, 4)
    assert _now(plan) == (3_770_000, 0, "main"), "the one nearest to being covered"
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS
    alert = SupplierAlert.objects.latest("pk")
    assert alert.kind == SupplierAlert.Kind.BELOW_COST and "۲۷۰,۰۰۰ تومان" in alert.body_html
    with pytest.raises(ValidationError):
        order(plan)

    owner = User.objects.create_superuser(phone="+989120000001")

    def price(new: int, **options: Any) -> None:
        plan.refresh_from_db()
        supplier_watch.save_sale_price(
            plan_id=plan.pk,
            token=supplier_watch.build_price_token(plan),
            user=owner,
            new_sale_price=Decimal(new),
            min_profit=None,
            **options,
        )

    with pytest.raises(supplier_watch.ApprovalValidationError):
        price(3_600_000)
    price(3_600_000, confirm_loss=Decimal(3_600_000))
    assert _now(plan) == (3_770_000, 5, "main"), "sold at a loss on the operator's word"
    order(plan)
    suppliers.says("main", 13.5, 5)
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS, "agreed to for that cost, not for more"
    price(4_500_000)
    assert _state(plan) == supplier_watch.FROM_THE_FIRST
    assert PlanWatchState.objects.get(plan=plan).accepted_cost is None


def test_an_alert_that_tells_a_profit_names_the_code_that_eats_it(
    suppliers: Suppliers, plan: Plan
) -> None:
    code = {"kind": DiscountCode.Kind.PERCENT, "is_active": True}
    DiscountCode.objects.create(code="SMALL5", value=5, **code)
    DiscountCode.objects.create(code="YALDA20", value=20, **code)
    _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 10, 5))
    suppliers.says("main", 10.5, 5)
    suppliers.says("main", 10.5, 0)
    suppliers.says("main", 10.5, 5)
    hike, moved, returned = SupplierAlert.objects.order_by("pk")
    assert hike.kind == SupplierAlert.Kind.PRICE_HIKE
    assert "سود هر فروش: ۴۵۵,۰۰۰ تومان" in hike.body_html
    assert "با کد تخفیف YALDA20 هر فروش ۲۴۵,۰۰۰ تومان ضرر دارد." in hike.body_html
    assert moved.kind == SupplierAlert.Kind.PRIMARY_UNUSABLE_BACKUP_READY
    assert "با کد تخفیف YALDA20 هر فروش ۱۰۰,۰۰۰ تومان ضرر دارد." in moved.body_html
    assert returned.kind == SupplierAlert.Kind.PRIMARY_RECOVERED
    assert "با کد تخفیف YALDA20 هر فروش ۲۴۵,۰۰۰ تومان ضرر دارد." in returned.body_html
    assert "SMALL5" not in hike.body_html + moved.body_html + returned.body_html


def test_the_operators_own_count_and_switch_still_hold(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=1)
    _link(plan, suppliers.says("main", 7, 50))
    order(plan)
    with pytest.raises(ValidationError):
        order(plan)
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=None, is_available=False)
    suppliers.says("main", 7, 60)
    plan.refresh_from_db()
    assert not plan.is_in_stock and not plan.is_available


def test_open_orders_are_kept_out_of_what_the_supplier_has(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    _link(plan, suppliers.says("main", 7, 2), suppliers.says("spare", 9, 4))
    first = order(plan)
    assert _now(plan) == (2_030_000, 1, "main")
    # Nothing is bought from the supplier before it is delivered, so its list still says two.
    suppliers.says("main", 7, 2)
    assert _now(plan) == (2_030_000, 1, "main")
    order(plan)
    _check()
    assert _now(plan) == (2_610_000, 4, "spare"), "both of the first are spoken for"
    owner = User.objects.create_superuser(phone="+989120000001")
    order_services.cancel_unpaid_item(item_id=first.pk, actor=owner, note="No longer wanted.")
    _check()
    assert _now(plan) == (2_030_000, 1, "main")


def test_nobody_buys_more_than_the_supplier_has(
    suppliers: Suppliers, order: Callable[..., OrderItem]
) -> None:
    plan = _make_plan(slug="many", max_quantity=5)
    _link(plan, suppliers.says("main", 7, 3))
    plan.refresh_from_db()
    assert cart_services._capacity(plan) == 3
    # A cart filled before the supplier sold some of it elsewhere.
    with pytest.raises(ValidationError, match="بیشتر از موجودی"):
        order(plan, quantity=4)
    order(plan, quantity=3)
    assert _now(plan) == (2_030_000, 0, "main")


def test_a_supplier_that_sends_its_stock_as_the_most_one_order_may_hold_is_followed(
    suppliers: Suppliers, order: Callable[..., OrderItem]
) -> None:
    """Three real suppliers do. Taken for a limit, their last units froze the shop's own stock."""
    plan = _make_plan(slug="many", max_quantity=3)
    main = suppliers.says("main", 7, 3, max_quantity=3, name="ChatGPT Plus 45 days")
    spare = suppliers.says("spare", 9, 9)
    link, _ = _link(plan, main, spare)
    owner = User.objects.create_superuser(phone="+989120000001")
    supplier_watch.verify_plan_link(link.pk, user=owner)
    assert _now(plan) == (2_030_000, 3, "main")
    for left in (2, 1):
        suppliers.says("main", 7, left, max_quantity=left, name="ChatGPT Plus 45 days")
        assert _now(plan) == (2_030_000, left, "main"), "the word on its length still holds"
    order(plan)
    with pytest.raises(ValidationError, match="موجود نیست"):
        order(plan)


def test_the_last_unit_is_not_sold_again_right_after_its_delivery(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem], operator: User
) -> None:
    _link(plan, suppliers.says("main", 7, 1))
    item = order(plan)
    _deliver(item, operator)
    _check()
    assert _now(plan) == (2_030_000, 0, "main"), "the supplier's list is older than the delivery"
    suppliers.fails("main")
    _check(timedelta(hours=1))
    assert _now(plan) == (2_030_000, 0, "main")
    OrderItem.objects.filter(pk=item.pk).update(status=OrderItem.Status.REPLACEMENT_REQUESTED)
    _check()
    assert _now(plan) == (2_030_000, 0, "main"), "a claim does not send the unit back"
    suppliers.says("main", 7, 4)
    assert _now(plan) == (2_030_000, 4, "main"), "the next list has counted it"


def test_a_unit_sent_as_a_replacement_is_not_sold_again(
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    operator: User,
    clock: time_machine.Coordinates,
) -> None:
    _link(plan, suppliers.says("main", 7, 2))
    item = order(plan)
    _deliver(item, operator)
    clock.shift(timedelta(minutes=15))
    suppliers.says("main", 7, 1)
    clock.shift(60)
    _replace(item, operator)
    _check()
    assert _now(plan) == (2_030_000, 0, "main"), "the last one went to the first customer"
    suppliers.says("main", 7, 3)
    assert _now(plan) == (2_030_000, 3, "main"), "the next list has counted it"


def test_a_unit_delivered_while_a_list_is_being_read_is_not_sold_again(
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    operator: User,
    clock: time_machine.Coordinates,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _link(plan, suppliers.says("main", 7, 1))
    item = order(plan)
    answer = supplier_feed.fetch_upstream_products

    def slowly(**asked: Any) -> UpstreamResponse:
        listed = answer(**asked)
        clock.shift(20)
        _deliver(item, operator)
        clock.shift(20)
        return listed

    clock.shift(timedelta(minutes=15))
    monkeypatch.setattr(supplier_feed, "fetch_upstream_products", slowly)
    suppliers.read("main")
    assert _now(plan) == (2_030_000, 0, "main"), "the list was written while it was still there"


def test_a_delivered_last_unit_does_not_send_the_plan_back_and_forth(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem], operator: User
) -> None:
    """Each supplier's stock is weighed against its own list. Weighed against the list of the one
    in use, the empty supplier looked full again as soon as the plan had left it."""

    def deliver_the_last_one() -> None:
        _deliver(order(plan), operator)
        _check()

    def seen_in_four_minutes() -> set[tuple[int, int | None, str]]:
        return {(_check(), _now(plan))[1] for _minute in range(4)}

    _link(plan, suppliers.says("main", 7, 1), suppliers.says("spare", 9, 1))
    deliver_the_last_one()
    suppliers.says("spare", 9, 1)
    assert seen_in_four_minutes() == {(2_610_000, 1, "spare")}
    deliver_the_last_one()
    suppliers.says("main", 7, 0)
    ((_cost, left, _name),) = seen_in_four_minutes()
    assert (left, _state(plan)) == (0, supplier_watch.OUT_OF_STOCK)
    assert SupplierAlert.objects.count() == 2


def test_open_orders_use_up_the_suppliers_one_after_another(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    """One order needs one unit of one supplier, not one of each."""
    _link(
        plan,
        suppliers.says("main", 7, 2),
        suppliers.says("dear", 20, 9),
        suppliers.says("spare", 9, 2),
    )
    seen = []
    for _order in range(4):
        order(plan)
        _check()
        seen.append(_now(plan)[1:])
    # A supplier whose price loses money is not where an order is bought either.
    assert seen == [(1, "main"), (2, "spare"), (1, "spare"), (0, "dear")]
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS
    _expire(OrderItem.objects.earliest("pk"))
    _check()
    assert _now(plan) == (2_610_000, 1, "spare")


def test_a_unit_delivered_between_two_lists_does_not_cover_a_second_order(
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    operator: User,
    clock: time_machine.Coordinates,
) -> None:
    _link(plan, suppliers.says("main", 7, 1), suppliers.says("spare", 8, 1))
    first = order(plan)
    _check()
    order(plan)
    clock.shift(timedelta(minutes=15))
    suppliers.says("main", 7, 1)
    clock.shift(5)
    _deliver(first, operator)
    clock.shift(20)
    suppliers.says("spare", 8, 1)
    assert _now(plan)[1] == 0, "the second order needs the only unit of the spare"


def test_an_old_list_covers_only_what_was_not_delivered_since(
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    operator: User,
    clock: time_machine.Coordinates,
) -> None:
    _link(plan, suppliers.says("main", 7, 10), suppliers.says("spare", 8, 5))
    clock.shift(timedelta(minutes=15))
    suppliers.fails("main")
    for _ in range(8):
        clock.shift(5)
        _deliver(order(plan), operator)
    for _ in range(2):
        order(plan)
    clock.shift(timedelta(minutes=15))
    suppliers.says("spare", 8, 5)
    # Two are left of the ten and both are ordered, so the next orders are for the spare's five.
    seen = []
    for _ in range(5):
        seen.append(_now(plan)[1])
        order(plan)
        clock.shift(60)
        _check()
    assert (seen, _now(plan)[1]) == ([5, 4, 3, 2, 1], 0)


def test_an_expired_order_gives_its_unit_back_while_nobody_knows_the_stock(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    _link(plan, suppliers.says("main", 7, 2))
    suppliers.says("main", 7, None)
    assert (_state(plan), _now(plan)[1]) == (supplier_watch.UNDECIDED, 2)
    first, second = order(plan), order(plan)
    assert _now(plan)[1] == 0
    _expire(first)
    _expire(second)
    _check()
    _check()
    assert _now(plan)[1] == 2, "two people who never paid closed the sale for good"
    # The same when the buyer orders again, which cancels the order that ran out by itself.
    again = order(plan)
    Order.objects.filter(pk=again.order_id).update(
        created_at=timezone.now() - timedelta(hours=25), unpaid_expires_at=timezone.now()
    )
    plan.refresh_from_db()
    order_services.place_order(
        user=again.order.user, lines=[OrderLine(plan=plan, quantity=1)], email="buyer@gmail.com"
    )
    _check()
    assert _now(plan)[1] == 1
    # Where the stock is known, the check alone gives it back: never twice.
    suppliers.says("main", 7, 2)
    assert _now(plan)[1] == 1
    _expire(order(plan))
    assert _now(plan)[1] == 0
    _check()
    assert _now(plan)[1] == 1


def test_an_unpaid_order_that_ends_starts_no_sale_its_supplier_had_stopped(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    _link(plan, suppliers.says("main", 7, 3))
    kept, dropped = order(plan), order(plan)
    suppliers.says("main", 7, 0)
    assert (_state(plan), _now(plan)[1]) == (supplier_watch.OUT_OF_STOCK, 0)
    suppliers.says("main", 7, None)
    assert (_state(plan), _now(plan)[1]) == (supplier_watch.UNDECIDED, 0)
    _expire(dropped)
    _check()
    assert _now(plan)[1] == 0, "nobody is known to have it"
    # Where our own orders had taken the last ones, the one that is given up is there again.
    suppliers.says("main", 7, 2)
    order(plan)
    suppliers.says("main", 7, None)
    assert (_state(plan), _now(plan)[1]) == (supplier_watch.UNDECIDED, 0)
    _expire(kept)
    _check()
    assert _now(plan)[1] == 1


@pytest.mark.parametrize("is_known", [True, False])
def test_an_unpaid_order_holds_a_suppliers_unit_for_two_hours(
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    operator: User,
    clock: time_machine.Coordinates,
    is_known: bool,
) -> None:
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=9)
    _link(plan, suppliers.says("main", 7, 3))
    if not is_known:
        suppliers.says("main", 7, None)
        assert _state(plan) == supplier_watch.UNDECIDED
    dropped, expired, paid = order(plan), order(plan), order(plan)
    clock.shift(timedelta(hours=1, minutes=59))
    _check()
    assert _now(plan)[1] == 0
    clock.shift(60)
    _check()
    assert _now(plan)[1] == 3, "they can be sold again"
    assert plan.stock_quantity == 6, "the shop's own units wait the whole day"
    # Whatever becomes of these orders, nothing is given back a second time.
    order_services.cancel_unpaid_order(order_id=dropped.order_id, actor=dropped.order.user)
    _expire(expired)
    _check()
    assert (_now(plan)[1], plan.stock_quantity) == (3, 8)
    _pay(paid, operator)
    assert _now(plan)[1] == 2, "taken at once, before another customer can order it"
    _check()
    assert (_now(plan)[1], plan.stock_quantity) == (2, 8)
    order(plan)
    _check()
    assert (_now(plan)[1], plan.stock_quantity) == (1, 7)


def test_a_payment_within_two_hours_takes_nothing_twice(
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    operator: User,
    clock: time_machine.Coordinates,
) -> None:
    _link(plan, suppliers.says("main", 7, 3))
    item = order(plan)
    clock.shift(timedelta(hours=1))
    _pay(item, operator)
    assert _now(plan)[1] == 2
    clock.shift(timedelta(hours=2))
    _check()
    assert _now(plan)[1] == 2, "a paid order holds its unit until it is delivered"


def test_a_replacement_is_taken_from_the_last_number_nobody_can_renew(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem], operator: User
) -> None:
    _link(plan, suppliers.says("main", 7, 3))
    suppliers.says("main", 7, None)
    item = order(plan)
    _deliver(item, operator)
    _check()
    assert _now(plan)[1] == 2
    _replace(item, operator)
    _check()
    assert (_state(plan), _now(plan)[1]) == (supplier_watch.UNDECIDED, 1)


def test_a_unit_nobody_could_supply_does_not_come_back_while_the_stock_is_unclear(
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    operator: User,
    clock: time_machine.Coordinates,
) -> None:
    _link(plan, suppliers.says("main", 7, 1))
    item = order(plan)
    _pay(item, operator)
    suppliers.says("main", 7, None)
    clock.shift(60)
    _check()
    assert _now(plan)[1] == 0
    item.refresh_from_db()
    order_services.cancel_paid_item(
        order_id=item.order_id,
        item_id=item.pk,
        actor=operator,
        expected_event_id=item.events.latest("pk").pk,
        reason=OrderItem.CancelReason.SUPPLY_FAILURE,
        note="nobody has it",
    )
    clock.shift(60)
    _check()
    assert _now(plan)[1] == 0


def test_a_sold_unit_stays_sold_after_the_details_of_its_delivery_are_deleted(
    suppliers: Suppliers,
    plan: Plan,
    order: Callable[..., OrderItem],
    operator: User,
    clock: time_machine.Coordinates,
    settings: Any,
) -> None:
    _link(plan, suppliers.says("main", 7, 1))
    clock.shift(60)
    item = order(plan)
    _deliver(item, operator)
    settings.SUPPLIER_CONNECTIONS = {}
    clock.shift(timedelta(days=400))
    assert order_services.delete_expired_details()
    assert not item.deliveries.exists()
    _check()
    assert _now(plan)[1] == 0


def test_a_manual_offer_is_sold_without_a_limit(suppliers: Suppliers, plan: Plan) -> None:
    main = suppliers.says("main", 7, 5)
    _link(plan, main)
    SupplierItem.objects.filter(pk=main.pk).update(stock_status="manual", available=None)
    _check()
    assert _now(plan) == (2_030_000, None, "main")
    assert plan.is_in_stock


def test_a_new_rate_moves_every_linked_cost_and_stops_what_it_makes_a_loss(
    suppliers: Suppliers, plan: Plan
) -> None:
    dear = _make_plan(slug="dear", cost_price=1, sale_price=5_000_000)
    offer = suppliers.says("main", 7, 5)
    _link(plan, offer)
    _link(dear, offer)
    alone = _make_plan(slug="alone", cost_price=1_234_000)
    supplier_feed.save_shared_usdt_rate(600_000)
    assert _now(plan) == (4_200_000, 0, "main")
    assert _now(dear) == (4_200_000, 5, "main")
    alone.refresh_from_db()
    assert alone.cost_price == 1_234_000, "a plan without a supplier keeps what was typed"
    assert not SupplierAlert.objects.exists()


def test_a_rate_saved_while_the_check_waits_for_its_turn_is_the_one_it_counts_with(
    suppliers: Suppliers, plan: Plan, monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = suppliers.says("main", 7, 5)
    _link(plan, offer)
    SupplierItem.objects.filter(pk=offer.pk).update(available=4)
    take_the_locks = supplier_watch._watch_states_locked

    def after_somebody_else(plans: Any) -> Any:
        SupplierSettings.objects.update(usdt_rate_toman=300_000)
        return take_the_locks(plans)

    monkeypatch.setattr(supplier_watch, "_watch_states_locked", after_somebody_else)
    _check()
    assert _now(plan) == (2_100_000, 4, "main")


def test_a_currency_with_a_rate_of_its_own_gives_a_cost(suppliers: Suppliers, plan: Plan) -> None:
    offer = suppliers.says("main", 640, 5, currency="RUB")
    assert offer.usd_equivalent_price is None
    _link(plan, offer)
    assert _now(plan) == (2_088_000, 5, "main"), "no cost can be counted, so the typed one stays"
    supplier_feed.save_shared_usdt_rate(RATE, other_rates={"RUB": Decimal(80)})
    assert _now(plan) == (2_320_000, 5, "main")
    suppliers.says("main", 720, 5, currency="RUB")
    assert _now(plan) == (2_610_000, 5, "main")
    supplier_feed.save_shared_usdt_rate(RATE)
    assert supplier_feed.currency_rates() == {"RUB": Decimal(80)}, "left alone unless it is given"
    supplier_feed.save_shared_usdt_rate(RATE, other_rates={})
    offer.refresh_from_db()
    assert offer.usd_equivalent_price is None


@pytest.mark.parametrize(
    ("a_year", "half_a_year"),
    [
        # Three offers of four say their length in the name alone.
        ({"name": "ChatGPT Plus 12M"}, {"name": "ChatGPT Plus 6M"}),
        (
            {"name": "ChatGPT Plus", "duration_days": 365},
            {"name": "ChatGPT Plus", "duration_days": 180},
        ),
    ],
)
def test_an_offer_that_differs_from_the_plan_waits_for_one_word(
    suppliers: Suppliers, plan: Plan, a_year: dict[str, Any], half_a_year: dict[str, Any]
) -> None:
    _link(plan, suppliers.says("main", 7, 5))
    (year,) = _link(plan, suppliers.says("year", 5, 5, **a_year))
    owner = User.objects.create_superuser(phone="+989120000001")
    supplier_watch.set_primary_link(year.pk)
    assert _now(plan) == (2_030_000, 5, "main")
    supplier_watch.verify_plan_link(year.pk, user=owner)
    assert _now(plan) == (1_450_000, 5, "year")
    suppliers.says("year", 5, 5, **half_a_year)
    assert _now(plan)[2] == "main", "the word was given for a year"


def test_a_rewritten_description_stops_nothing(suppliers: Suppliers, plan: Plan) -> None:
    (link,) = _link(plan, suppliers.says("main", 7, 5))
    suppliers.says("main", 7, 6, description="A new text of the supplier.")
    assert _now(plan) == (2_030_000, 6, "main")
    assert _state(plan) == supplier_watch.FROM_THE_FIRST


def test_an_offer_sold_only_in_twos_is_never_used(suppliers: Suppliers, plan: Plan) -> None:
    (link,) = _link(plan, suppliers.says("main", 7, 5, min_quantity=2))
    owner = User.objects.create_superuser(phone="+989120000001")
    with pytest.raises(supplier_watch.WatchServiceError) as refused:
        supplier_watch.verify_plan_link(link.pk, user=owner)
    assert refused.value.code == "incompatible_min_quantity"
    assert _now(plan) == (2_088_000, None, "")


def test_the_operator_reorders_and_removes_suppliers_with_effect_at_once(
    suppliers: Suppliers, plan: Plan
) -> None:
    main, spare = _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 9, 4))
    supplier_watch.move_plan_link(spare.pk, "up")
    assert _now(plan) == (2_610_000, 4, "spare")
    supplier_watch.remove_plan_link(spare.pk)
    assert _now(plan) == (2_030_000, 5, "main")
    suppliers.says("main", 7, 0)
    assert not plan.is_in_stock or _now(plan)[1] == 0
    supplier_watch.remove_plan_link(main.pk)
    assert _now(plan) == (2_030_000, None, ""), "the stock is the operator's own again"
    assert plan.is_in_stock


def test_removing_the_supplier_in_use_does_not_make_the_stock_endless(
    suppliers: Suppliers, plan: Plan, order: Callable[..., OrderItem]
) -> None:
    waiting = suppliers.says("spare", 8, 5, name="ChatGPT Plus 3 months")
    main, spare = _link(plan, suppliers.says("main", 7, 2), waiting)
    supplier_watch.remove_plan_link(main.pk)
    assert (_now(plan), _state(plan)) == ((2_030_000, 2, ""), supplier_watch.UNDECIDED)
    order(plan)
    _check()
    order(plan)
    _check()
    assert _now(plan)[1] == 0
    supplier_watch.verify_plan_link(spare.pk, user=None)
    assert _now(plan) == (2_320_000, 3, "spare")


def test_removing_a_supplier_starts_no_stopped_sale_unseen(
    suppliers: Suppliers, plan: Plan, panel: Client
) -> None:
    waiting = suppliers.says("spare", 8, 5, name="ChatGPT Plus 3 months")
    main, spare = _link(plan, suppliers.says("main", 7, 5), waiting)
    suppliers.says("main", 14, 5)
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS

    def remove(link: PlanSupplierLink) -> str:
        url = reverse("admin:catalog_product_supplier_watch_link_remove", args=[link.pk])
        return str([*panel.post(url, follow=True).context["messages"]][-1])

    assert "تأییدش کنید تا این پلن دوباره فروخته شود" in remove(main)
    assert _now(plan) == (4_060_000, 0, "")
    # With nobody left the plan is the operator's own again, and they read what that means.
    told = remove(spare)
    assert "الان بدون تأمین‌کننده فروخته می‌شود و هر فروش ۵۶۰,۰۰۰ تومان ضرر دارد" in told
    assert _now(plan) == (4_060_000, None, "")


def test_a_discount_that_starts_by_the_clock_is_weighed_by_the_minute(
    suppliers: Suppliers, plan: Plan
) -> None:
    _link(plan, suppliers.says("main", 7, 5))
    Plan.objects.filter(pk=plan.pk).update(
        promo_price=2_000_000, promo_starts_at=timezone.now() + timedelta(minutes=10)
    )
    assert _check() == 0
    assert _check(timedelta(minutes=11)) == 1
    assert _state(plan) == supplier_watch.STOPPED_FOR_LOSS


def test_every_linked_supplier_is_read_again_and_again(suppliers: Suppliers, plan: Plan) -> None:
    draft = _make_plan(slug="draft", status=Product.Status.DRAFT)
    _link(plan, suppliers.says("main", 7, 5))
    _link(draft, suppliers.says("spare", 9, 4))
    suppliers.says("unlinked", 9, 4)
    assert supplier_watch.enqueue_due_linked_refreshes() == [], "all three were read just now"
    SupplierSnapshot.objects.update(last_attempted_at=timezone.now() - timedelta(minutes=16))
    suppliers.lists["main"][0]["price"] = 8  # type: ignore[index]
    jobs = supplier_watch.enqueue_due_linked_refreshes()
    assert {job.supplier.key for job in jobs} == {"main", "spare"}
    for job in jobs:
        supplier_feed.run_supplier_refresh_job(job.pk)
    assert _now(plan) == (2_320_000, 5, "main")


@pytest.mark.parametrize(
    ("code", "tries", "told_at"),
    [
        ("timeout", [3, 6, 9, 12, 27], 12),
        ("upstream_error", [3, 6, 9, 12, 27], 12),
        ("incomplete_feed", [3, 6, 9, 12, 27], 12),
        ("auth_failed", [15], 15),
        ("rate_limited", [15], 15),
    ],
)
def test_a_failure_that_may_pass_is_asked_again_within_minutes(
    suppliers: Suppliers,
    plan: Plan,
    clock: time_machine.Coordinates,
    code: str,
    tries: list[int],
    told_at: int,
) -> None:
    """A slow answer is no reason to sell at an old price for a quarter of an hour. A refused key
    is not asked about more often, and either way the operator hears within that quarter."""
    _link(plan, suppliers.says("main", 7, 5))

    def asked() -> bool:
        jobs = supplier_watch.enqueue_due_linked_refreshes()
        for job in jobs:
            supplier_feed.run_supplier_refresh_job(job.pk)
        return bool(jobs)

    clock.shift(timedelta(minutes=15))
    suppliers.lists["main"] = UpstreamResponse(error_code=code)
    assert asked()
    seen, told = [], []
    for minute in range(1, 28):
        clock.shift(timedelta(minutes=1))
        if asked():
            seen.append(minute)
        if SupplierAlert.objects.exists():
            told.append(minute)
    assert (seen, told[0]) == (tries, told_at)
    assert SupplierAlert.objects.get().kind == "supplier_unverified"


def test_a_clock_set_back_does_not_hold_the_alert(
    suppliers: Suppliers, plan: Plan, clock: time_machine.Coordinates
) -> None:
    _link(plan, suppliers.says("main", 7, 5))
    suppliers.fails("main")
    clock.shift(timedelta(hours=-1))
    suppliers.fails("main")
    assert SupplierAlert.objects.get().kind == "supplier_unverified"


def test_suppliers_that_hang_do_not_fill_the_queue(
    suppliers: Suppliers, clock: time_machine.Coordinates, settings: Any
) -> None:
    """The queue also carries the minute's own work, the alerts among it."""
    settings.SUPPLIER_WORKER_THREADS = 2
    for number in range(5):
        offer = suppliers.says(f"s{number}", 7, 5)
        _link(_make_plan(slug=f"plan-{number}"), offer)
    clock.shift(timedelta(minutes=16))
    waiting = supplier_watch.enqueue_due_linked_refreshes()
    assert len(waiting) == 2
    assert supplier_watch.enqueue_due_linked_refreshes() == [], "nobody has begun with these"
    supplier_feed.run_supplier_refresh_job(waiting[0].pk)
    assert len(supplier_watch.enqueue_due_linked_refreshes()) == 1


def test_a_supplier_that_answers_the_second_time_troubles_nobody(
    suppliers: Suppliers, plan: Plan, clock: time_machine.Coordinates
) -> None:
    _link(plan, suppliers.says("main", 7, 5))
    clock.shift(timedelta(minutes=15))
    answer, suppliers.lists["main"] = suppliers.lists["main"], UpstreamResponse(
        error_code="timeout"
    )
    for minutes in (0, 3):
        clock.shift(timedelta(minutes=minutes))
        (job,) = supplier_watch.enqueue_due_linked_refreshes()
        supplier_feed.run_supplier_refresh_job(job.pk)
        answer[0]["price"] = 8  # type: ignore[index, call-overload]
        suppliers.lists["main"] = answer
    assert _now(plan) == (2_320_000, 5, "main")
    assert not SupplierAlert.objects.filter(plan=None).exists()
    clock.shift(timedelta(minutes=14))
    assert supplier_watch.enqueue_due_linked_refreshes() == [], "back to its own interval"


def test_the_program_does_all_of_it_every_minute_by_itself(
    suppliers: Suppliers, plan: Plan, settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody presses anything here: only what the program runs by its own clock is called."""
    settings.TELEGRAM_BOT_TOKEN, settings.OPERATOR_TELEGRAM_CHAT_ID = "123:fake", 42
    told: list[str] = []
    monkeypatch.setattr(
        telegram,
        "send_message",
        lambda _chat, text, **_options: (told.append(text), {"message_id": len(told)})[1],
    )
    clock = supplier_queue.SUPPLIER_HUEY.read_periodic
    for minute in (0, 17, 59):
        due = {type(task) for task in clock(datetime(2026, 12, 23, 4, minute))}
        assert supplier_queue.run_supplier_watch_tick.task_class in due, minute

    def a_minute_passes() -> None:
        supplier_queue.run_supplier_watch_tick.call_local()
        for job in SupplierRefreshJob.objects.filter(status=SupplierRefreshJob.Status.QUEUED):
            supplier_queue.execute_supplier_refresh_job.call_local(job.pk)

    _link(plan, suppliers.says("main", 7, 5), suppliers.says("spare", 9, 4))
    suppliers.lists["main"][0]["stock"] = 0  # type: ignore[index]
    a_minute_passes()
    assert _now(plan) == (2_030_000, 5, "main"), "its list is not due yet"
    SupplierSnapshot.objects.update(last_attempted_at=timezone.now() - timedelta(minutes=16))
    a_minute_passes()
    assert _now(plan) == (2_610_000, 4, "spare")
    # What moves without a new list, and the operator's messages, are the same clock's work.
    SupplierItem.objects.update(stock_status="out_of_stock", available=0)
    a_minute_passes()
    assert _now(plan)[1] == 0
    moved, stopped = told
    assert "رفتن به تأمین‌کننده‌ی جایگزین" in moved and "فروش متوقف شد" in stopped


def test_a_message_that_is_no_longer_so_is_not_sent_late(
    suppliers: Suppliers, plan: Plan, settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.TELEGRAM_BOT_TOKEN, settings.OPERATOR_TELEGRAM_CHAT_ID = "123:made-up", 42
    is_down, sent = True, []

    def send(_chat: int, text: str, **_options: Any) -> dict[str, int]:
        if is_down:
            raise telegram.TelegramError(None)
        sent.append(text)
        return {"message_id": len(sent)}

    monkeypatch.setattr(telegram, "send_message", send)
    _link(plan, suppliers.says("main", 7, 5))
    suppliers.says("main", 7, 0)
    supplier_watch.deliver_due_supplier_alerts()
    is_down = False
    suppliers.says("main", 7, 5)
    supplier_watch.deliver_due_supplier_alerts(now=timezone.now() + timedelta(hours=1))
    assert len(sent) == 1 and "فروش دوباره شروع شد" in sent[0]
    # Good news is written as already handled, and it can be out of date just the same.
    suppliers.says("main", 7, 0)
    is_down = True
    suppliers.says("main", 7, 2)
    supplier_watch.deliver_due_supplier_alerts()
    is_down = False
    suppliers.says("main", 7, 0)
    for hours in (1, 2):
        supplier_watch.deliver_due_supplier_alerts(now=timezone.now() + timedelta(hours=hours))
    assert len(sent) == 2 and "فروش متوقف شد" in sent[1]


@pytest.mark.django_db(transaction=True)
def test_two_customers_never_buy_the_suppliers_last_one(suppliers: Suppliers, plan: Plan) -> None:
    _link(plan, suppliers.says("main", 7, 1))
    buyers = [User.objects.create_user(phone=f"+98912000005{i}") for i in range(4)]
    start, bought, refused = threading.Barrier(4), [], []

    def buy(buyer: User) -> None:
        close_old_connections()
        try:
            line = OrderLine(plan=Plan.objects.get(pk=plan.pk), quantity=1)
            start.wait(timeout=10)
            order_services.place_order(user=buyer, lines=[line], email="buyer@gmail.com")
            bought.append(buyer)
        except ValidationError:
            refused.append(buyer)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=buy, args=(buyer,)) for buyer in buyers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert (len(bought), len(refused)) == (1, 3)
    plan.refresh_from_db()
    assert plan.supplier_stock == 0
    assert OrderItem.objects.filter(plan=plan).count() == 1


@pytest.fixture
def panel(client: Client, suppliers: Suppliers) -> Client:
    owner = User.objects.create_superuser("owner-rates@example.test", phone="09120000191")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    return client


def _save_rates(panel: Client, **typed: str) -> tuple[list[str], str]:
    """What the shared box says after a save, and the box itself on the page that follows."""
    page = panel.post(
        reverse("admin:catalog_product_supplier_rate"),
        {"next": reverse("admin:catalog_product_supplier_watch"), **typed},
        follow=True,
    )
    body = page.content.decode()
    return [str(message) for message in page.context["messages"]], body[
        body.index('<details class="supply-rate"') : body.index("</details>")
    ]


def test_a_new_rate_says_which_sales_it_stopped_and_started(
    panel: Client, plan: Plan, suppliers: Suppliers
) -> None:
    _link(plan, suppliers.says("main", 7, 5))
    told, _ = _save_rates(panel, usdt_rate="600000", confirmed_usdt_rate="600000")
    assert "۱ پلن ضرر می‌دهد و فروششان متوقف شد" in told[-1] and "?filter=stopped" in told[-1]
    assert (_now(plan)[:2], _state(plan)) == ((4_200_000, 0), supplier_watch.STOPPED_FOR_LOSS)
    told, _ = _save_rates(panel, usdt_rate="300000", confirmed_usdt_rate="300000")
    assert "فروش ۱ پلن دوباره شروع شد" in told[-1]
    assert _now(plan) == (2_100_000, 5, "main")
    # The same rate again only says that it was saved.
    assert len(_save_rates(panel, usdt_rate="300000")[0]) == 1
    # Without a rate the last cost stays, and the page says so.
    told, _ = _save_rates(panel, usdt_rate="")
    assert "نرخ جدید را ثبت کنید تا قیمت تأمین پلن‌ها دوباره به‌روز شود" in told[0]
    assert _now(plan)[:2] == (2_100_000, 5)


def test_other_currencies_get_their_rate_in_the_same_box(
    panel: Client, plan: Plan, suppliers: Suppliers
) -> None:
    _, box = _save_rates(panel, usdt_rate="290000")
    assert "rate_RUB" not in box
    _link(plan, suppliers.says("main", 800, 5, currency="RUB"))
    # What it costs cannot be counted yet, so the plan keeps the cost it had.
    assert _now(plan)[:2] == (2_088_000, 5)
    # One that is not a number is refused beside its field, and nothing of the box is saved.
    told, box = _save_rates(panel, usdt_rate="300000", rate_RUB="۸۰ روبل")
    assert (told, supplier_feed.get_shared_usdt_rate()) == ([], RATE)
    assert " open" in box.split(">", 1)[0] and "۸۰ روبل" in box and "300000" in box
    assert "نرخ را با عدد وارد کنید" in box
    told, box = _save_rates(panel, usdt_rate="290000", rate_RUB="۸۰")
    assert told == ["نرخ‌ها ذخیره شد."] and 'value="80"' in box
    assert _now(plan)[:2] == (2_900_000, 5)
    # Ten times the last one would make every plan priced in it look ten times cheaper.
    slip = {"usdt_rate": "290000", "rate_RUB": "815"}
    told, box = _save_rates(panel, **slip)
    assert told == [] and "نرخ قبلی (۸۰) فرق دارد" in box
    assert 'name="confirmed_rate_RUB" value="815"' in box and "confirmed_usdt_rate" not in box
    assert _now(plan)[:2] == (2_900_000, 5)
    told, _ = _save_rates(panel, **slip, confirmed_rate_RUB="815")
    assert told == ["نرخ‌ها ذخیره شد."] and _now(plan)[:2] == (284_664, 5)
    # The phone keeps this box inside the tools of a supplier's own page.
    own = reverse("admin:catalog_product_supplier_detail", args=["main"])
    page = panel.post(own, {"action": "save_rate", **slip, "rate_RUB": "80 rub"}, follow=True)
    assert re.search(r'<details class="[^"]*supply-tools" open>', page.content.decode())


def test_a_box_opened_before_another_save_does_not_bring_its_old_rate_back(
    panel: Client, plan: Plan, suppliers: Suppliers
) -> None:
    """The box posts every rate it showed, also the ones nobody touched."""

    def fields(box: str) -> dict[str, str]:
        return dict(re.findall(r'name="(\w*rate\w*)"[^>]*?value="([^"]*)"', box))

    _link(plan, suppliers.says("main", 7, 5), suppliers.says("rubles", 800, 5, currency="RUB"))
    opened = fields(_save_rates(panel, usdt_rate="290000", rate_RUB="80")[1])
    supplier_feed.save_shared_usdt_rate(350_000)

    # A slip in one box: the page that comes back shows the newer rate in the other.
    told, box = _save_rates(panel, **{**opened, "rate_RUB": "80 rub"})
    assert told == [] and fields(box)["usdt_rate"] == "350,000"
    # The same when the answer to that slip was lost and the rate moved before the box reopened.
    pages = {"next": reverse("admin:catalog_product_supplier_watch")}
    slip = {**opened, "usdt_rate_shown": "350,000", "usdt_rate": "350,000", "rate_RUB": "80 rub"}
    panel.post(reverse("admin:catalog_product_supplier_rate"), {**pages, **slip})
    supplier_feed.save_shared_usdt_rate(360_000, other_rates={"RUB": Decimal(80)})
    body = panel.get(pages["next"]).content.decode()
    box = body[body.index('<details class="supply-rate"') :]
    assert fields(box)["usdt_rate"] == "360,000" and "80 rub" in box
    supplier_feed.save_shared_usdt_rate(350_000, other_rates={"RUB": Decimal(80)})
    told, _ = _save_rates(panel, **{**opened, "rate_RUB": "90"})
    assert told == ["نرخ‌ها ذخیره شد."] and _now(plan)[0] == 2_450_000
    assert supplier_feed.currency_rates() == {"RUB": Decimal(90)}

    # A rate typed over one that changed meanwhile is asked about once, beside what it is now.
    told, box = _save_rates(panel, **{**opened, "usdt_rate": "300000", "rate_RUB": "80"})
    assert told == [] and "در همین فاصله عوض شده و الان این است: ۳۵۰,۰۰۰ تومان" in box
    assert supplier_feed.get_shared_usdt_rate() == 350_000
    assert fields(box)["usdt_rate"] == "300000" and fields(box)["rate_RUB"] == "90"
    told, _ = _save_rates(panel, **fields(box))
    assert supplier_feed.get_shared_usdt_rate() == 300_000
    assert supplier_feed.currency_rates() == {"RUB": Decimal(90)}


@pytest.mark.parametrize(
    ("typed", "read"),
    [
        ("81.5", "81.5"),
        ("۸۱٫۵", "81.5"),
        ("81/5", "81.5"),
        ("26,300", "26300"),
        ("۲۶٬۳۰۰", "26300"),
        ("1,234,567.5", "1234567.5"),
        *[(slip, None) for slip in ("81,5", "۸۱,۵۰", "8,15", "12,34,56", "1,2345", "0", "-5")],
        # No currency is worth that much: it is the rate of 81 written the other way round.
        ("0.0123", None),
        ("0.31", "0.31"),
    ],
)
def test_a_comma_in_a_currency_rate_parts_thousands_and_nothing_else(
    typed: str, read: str | None
) -> None:
    if read is None:
        with pytest.raises(ValidationError):
            supplier_feed.parse_currency_rate(typed)
    else:
        assert supplier_feed.parse_currency_rate(typed) == Decimal(read)


@pytest.mark.parametrize("is_rate_first", [True, False])
def test_a_price_beyond_counting_is_no_price_and_breaks_nothing(
    suppliers: Suppliers, plan: Plan, is_rate_first: bool
) -> None:
    _link(plan, suppliers.says("spare", 7, 5))
    rate = {"RUB": Decimal("0.0099")}
    if is_rate_first:
        supplier_feed.save_shared_usdt_rate(RATE, other_rates=rate)
    offer = suppliers.says("main", 9_999_999_999, 5, currency="RUB")
    if not is_rate_first:
        supplier_feed.save_shared_usdt_rate(RATE, other_rates=rate)
        offer.refresh_from_db()
    assert offer.usd_equivalent_price is None
    assert suppliers.says("main", 100, 4, currency="RUB").usd_equivalent_price == Decimal(
        "10101.0101"
    )
    assert _now(plan) == (2_030_000, 5, "spare")


def test_the_rate_says_when_it_is_old(panel: Client) -> None:
    def says_it_is_old() -> bool:
        page = panel.get(reverse("admin:catalog_product_supplier_watch")).content.decode()
        return "۳ روز پیش" in page.replace("\N{NO-BREAK SPACE}", " ")

    assert not says_it_is_old()
    SupplierSettings.objects.update(usdt_rate_at=timezone.now() - timedelta(days=3, hours=1))
    assert says_it_is_old()
    # Saving the same number again is standing behind it today.
    _save_rates(panel, usdt_rate=str(RATE))
    assert not says_it_is_old()
