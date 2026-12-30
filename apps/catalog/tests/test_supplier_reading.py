"""A supplier's list is read as far as it can be, asked for again when the service stumbles, and
when it cannot be used the operator is told exactly why.

The answers are made up. What reads, saves and shows them is the shop's own code.
"""

from __future__ import annotations

import gzip
import json
import re
import socket
import ssl
import threading
import time
import zlib
from collections.abc import Callable
from datetime import timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog import supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    SupplierItem,
    SupplierItemChange,
    SupplierRefreshJob,
    SupplierSnapshot,
)
from apps.catalog.supplier_adapters import (
    AdapterCatalogResult,
    NormalizedSupplierItem,
    SupplierAdapterError,
    SupplierConnection,
    UpstreamResponse,
    base,
    get_adapter,
)
from apps.catalog.supplier_adapters.structured_items import clean_markup_text
from apps.catalog.tests.test_plan_follows_supplier import (  # noqa: F401 (fixtures)
    Suppliers,
    _link,
    _now,
    _state,
    plan,
    suppliers,
)
from apps.catalog.tests.test_supplier_feed import _make_local_tls_cert, _start_tls_server
from apps.core.admin_site import PASSWORD_BACKEND

KEY = "secret-test-key"
ADAPTERS = ("flat_catalog_v1", "dual_currency_v1", "buyer_envelope_v2")


def _conn(
    adapter: str = "flat_catalog_v1", url: str = "https://supplier.example/list", **settings: Any
) -> Any:
    return SupplierConnection(
        profile_key="shop",
        adapter=adapter,
        products_url=url,
        balance_url="",
        api_key=KEY,
        auth_header="X-Api-Key",
        **settings,
    )


def _offer(adapter: str, number: int = 1, **fields: Any) -> dict[str, Any]:
    """One product as this wire format writes it. ``fields`` use the same names for all three."""
    values = {"id": f"p-{number}", "name": f"Plan {number}", "price": 5, "stock": 3, **fields}
    if adapter == "flat_catalog_v1":
        renamed = {"min": "min_quantity", "max": "max_quantity", "warranty": "warranty_days"}
        return {renamed.get(name, name): value for name, value in values.items()}
    if adapter == "dual_currency_v1":
        price = values.pop("price")
        cents = price * 100 if isinstance(price, (int, float)) else price
        tiers = {"priceBotVnd": "", "priceCtvVnd": "", "priceUsdtCents": cents}
        if "warranty" in values:
            values["warrantyDays"] = values.pop("warranty")
        return {**values, **tiers}
    return {
        "productId": values["id"],
        "name": values["name"],
        "description": values.get("description"),
        "price": {"amount": values["price"], "currency": "USD"},
        "availability": {"available": values["stock"], "sold": values.get("sold", 0)},
        "purchaseRequirements": {"quantityFixed": values["min"]} if "min" in values else {},
    }


def _list(adapter: str, offers: list[Any]) -> bytes:
    around = {
        "flat_catalog_v1": {},
        "dual_currency_v1": {"shop": "sample", "agent": False},
        "buyer_envelope_v2": {"success": True, "walletCurrency": "USD"},
    }[adapter]
    return json.dumps({**around, "products": offers}).encode()


def _read(body: bytes, adapter: str = "flat_catalog_v1", **settings: Any) -> AdapterCatalogResult:
    return get_adapter(adapter).fetch_catalog(
        _conn(adapter, **settings),
        fetcher=lambda **_: UpstreamResponse(status=200, body=body),
        deadline=base.time.monotonic() + 45,
    )


def _refused(body: bytes, adapter: str = "flat_catalog_v1", **settings: Any) -> tuple[str, str]:
    with pytest.raises(SupplierAdapterError) as refused:
        _read(body, adapter, **settings)
    return refused.value.code, refused.value.detail


def _one(adapter: str, **fields: Any) -> NormalizedSupplierItem:
    (item,) = _read(_list(adapter, [_offer(adapter, **fields)]), adapter).items
    return item


@pytest.mark.parametrize("adapter", ADAPTERS)
class TestOptionalFields:
    @pytest.mark.parametrize(
        ("sent", "status", "available"),
        [
            (-3, "out_of_stock", 0),
            (0, "out_of_stock", 0),
            ("12", "in_stock", 12),
            (12.0, "in_stock", 12),
            (True, "in_stock", None),
            (False, "out_of_stock", 0),
            ("plenty", "unknown", None),
            (2.5, "unknown", None),
            ([4], "unknown", None),
            (10**12, "in_stock", base.MAX_SOLD_OR_STOCK),
        ],
    )
    def test_stock(self, adapter: str, sent: Any, status: str, available: int | None) -> None:
        item = _one(adapter, stock=sent)
        assert (item.stock_status, item.available) == (status, available)

    def test_minus_one_keeps_its_meaning(self, adapter: str) -> None:
        expected = "manual" if adapter == "flat_catalog_v1" else "unknown"
        assert (_one(adapter, stock=-1).stock_status, _one(adapter, stock=-1).available) == (
            expected,
            None,
        )

    @pytest.mark.parametrize("sent", [-1, "many", None, [], 1.5, True])
    def test_sold(self, adapter: str, sent: Any) -> None:
        assert _one(adapter, sold=sent).sold == 0
        assert _one(adapter, sold="7").sold == 7

    @pytest.mark.parametrize("sent", [5, None, ["a"], {"a": 1}])
    def test_a_description_that_is_no_text(self, adapter: str, sent: Any) -> None:
        assert _one(adapter, description=sent).description == ""

    def test_long_or_unsavable_text_is_cut_and_cleaned(self, adapter: str) -> None:
        item = _one(adapter, name="n" * 900, description="a\x00b\ud800c" + "d" * 30_000)
        assert item.name == "n" * 500
        assert item.description.startswith("abcd")
        assert 19_990 < len(item.description) <= 20_000

    @pytest.mark.parametrize(
        ("sent", "stored"),
        [(1.23455, "1.2346"), (1.23454, "1.2345"), ("2.50", "2.5"), (3.0, "3")],
    )
    def test_a_price_is_rounded_half_up_to_what_is_stored(
        self, adapter: str, sent: Any, stored: str
    ) -> None:
        if adapter == "dual_currency_v1":
            sent = str(base.Decimal(str(sent)) * 100)
        assert _one(adapter, price=sent).price_amount == stored


@pytest.mark.parametrize(
    ("field", "sent", "attribute", "read"),
    [
        *[("min", bad, "min_quantity", 1) for bad in (0, -4, "few", None, 2.5, True, [])],
        ("min", "3", "min_quantity", 3),
        *[("max", bad, "max_quantity", None) for bad in (0, -4, "few", None, 2.5, [])],
        ("max", 9.0, "max_quantity", 9),
        *[("warranty", bad, "structured_warranty_days", None) for bad in (-1, "long", 10**9, [])],
        ("warranty", "30", "structured_warranty_days", 30),
        *[("duration_days", bad, "duration_days", None) for bad in (-1, "month", 10**9, {})],
        ("duration_days", 30.0, "duration_days", 30),
        ("warranty_hours", "x", "structured_warranty_minutes", None),
        ("terms", "none", "duration_days", None),
        ("price_rub", "free", "secondary_price_amount", None),
    ],
)
def test_optional_fields_of_structured_lists(
    field: str, sent: Any, attribute: str, read: Any
) -> None:
    prices = {"price_usd": 5} if field == "price_rub" else {}
    assert getattr(_one("flat_catalog_v1", **{field: sent, **prices}), attribute) == read


def test_a_price_that_would_become_nothing_is_no_price() -> None:
    assert _refused(_list("flat_catalog_v1", [_offer("flat_catalog_v1", price=0.00001)])) == (
        "invalid_payload",
        "skipped:1/1 field:price",
    )


@pytest.mark.parametrize("adapter", ADAPTERS)
class TestOneOddProduct:
    @pytest.mark.parametrize(
        ("broken", "reason", "known"),
        [
            ({"id": None}, "id", False),
            ({"id": "x" * 200}, "id", False),
            ({"name": "  "}, "name", True),
            ({"name": 7}, "name", True),
            ({"price": None}, "price", True),
            ({"price": "ask"}, "price", True),
            ({"price": -5}, "price", True),
            ({"price": 99_000_000}, "price", True),
        ],
    )
    def test_it_is_left_out_and_the_rest_is_kept(
        self, adapter: str, broken: dict[str, Any], reason: str, known: bool
    ) -> None:
        good = [_offer(adapter, number) for number in (1, 2, 3)]
        result = _read(_list(adapter, [*good, _offer(adapter, 4, **broken)]), adapter)
        assert [item.product_id for item in result.items] == ["p-1", "p-2", "p-3"]
        assert (result.skipped, result.unread_ids) == (1, {"p-4"} if known else frozenset())
        assert not result.has_gaps

        alone = _refused(_list(adapter, [_offer(adapter, 4, **broken)]), adapter)
        assert alone == ("invalid_payload", f"skipped:1/1 field:{reason}")

    @pytest.mark.parametrize("price", [None, "", "ask"])
    def test_one_that_is_sold_out_needs_no_price(self, adapter: str, price: Any) -> None:
        gone = _offer(adapter, 4, price=price, stock=0)
        result = _read(_list(adapter, [_offer(adapter), gone]), adapter)
        assert [item.product_id for item in result.items] == ["p-1"]
        assert (result.sold_out_ids, result.unread_ids, result.skipped) == ({"p-4"}, set(), 0)
        assert _read(_list(adapter, [gone]), adapter).sold_out_ids == {"p-4"}
        # Under one id with a product that is for sale, nobody knows which of the two it is.
        both = _read(_list(adapter, [gone, _offer(adapter, 4)]), adapter)
        assert both.items and not both.sold_out_ids

    @pytest.mark.parametrize("odd", [None, "text", 5, []])
    def test_an_entry_that_is_no_product_at_all(self, adapter: str, odd: Any) -> None:
        result = _read(_list(adapter, [_offer(adapter), odd]), adapter)
        assert (len(result.items), result.skipped) == (1, 1)

    @pytest.mark.parametrize(
        ("total", "broken", "kept"),
        [(4, 1, True), (4, 2, False), (10, 2, True), (10, 3, False), (40, 8, True), (40, 9, False)],
    )
    def test_too_many_of_them_refuse_the_list(
        self, adapter: str, total: int, broken: int, kept: bool
    ) -> None:
        offers = [
            _offer(adapter, number, **({"price": None} if number < broken else {}))
            for number in range(total)
        ]
        if kept:
            assert _read(_list(adapter, offers), adapter).skipped == broken
        else:
            assert _refused(_list(adapter, offers), adapter) == (
                "invalid_payload",
                f"skipped:{broken}/{total} field:price",
            )

    def test_one_entry_written_twice_is_one_product(self, adapter: str) -> None:
        offers = [_offer(adapter, 1), _offer(adapter, 2), _offer(adapter, 1)]
        result = _read(_list(adapter, offers), adapter)
        assert [item.product_id for item in result.items] == ["p-1", "p-2"]
        assert result.skipped == 0

    def test_two_products_under_one_id_are_neither_of_them(self, adapter: str) -> None:
        good = [_offer(adapter, number) for number in range(2, 10)]
        clash = [_offer(adapter, 1), _offer(adapter, 1, price=9), _offer(adapter, 1)]
        result = _read(_list(adapter, [*good, *clash[:2]]), adapter)
        assert "p-1" not in [item.product_id for item in result.items]
        assert (result.skipped, result.unread_ids) == (2, {"p-1"})
        assert _refused(_list(adapter, clash), adapter) == (
            "invalid_payload",
            "skipped:3/3 field:id",
        )


def _pages(*pages: list[dict[str, Any]]) -> Callable[..., UpstreamResponse]:
    total = sum(len(page) for page in pages)

    def fetch(*, query_params: dict[str, Any] | None = None, **_: Any) -> UpstreamResponse:
        number = int((query_params or {}).get("page", 1))
        answer = {"items": pages[number - 1], "total": total, "page": number, "pages": len(pages)}
        return UpstreamResponse(status=200, body=json.dumps(answer).encode())

    return fetch


def _read_pages(*pages: list[dict[str, Any]]) -> AdapterCatalogResult:
    return get_adapter("paginated_catalog_v1").fetch_catalog(
        _conn("paginated_catalog_v1"),
        fetcher=_pages(*pages),
        deadline=base.time.monotonic() + 45,
    )


def _numbered(*numbers: int) -> list[dict[str, Any]]:
    return [_offer("flat_catalog_v1", number) for number in numbers]


def test_a_product_that_moves_to_the_next_page_may_hide_another() -> None:
    result = _read_pages(_numbered(1, 2, 3), _numbered(3, 4, 5))
    assert [item.product_id for item in result.items] == ["p-1", "p-2", "p-3", "p-4", "p-5"]
    assert result.skipped == 1 and result.has_gaps

    with pytest.raises(SupplierAdapterError) as refused:
        _read_pages(_numbered(1, 2, 3), _numbered(1, 2, 3))
    assert refused.value.code == "incomplete_feed"


def test_a_group_whose_plans_cannot_be_read_costs_only_itself() -> None:
    group = {"id": "g", "name": "Group", "variants": "soon"}
    result = _read(_list("flat_catalog_v1", [*_numbered(1, 2), group]))
    assert len(result.items) == 2
    assert result.skipped == 1 and result.has_gaps


@pytest.mark.parametrize(
    "answer",
    [
        {"success": False, "message": "Invalid key", "products": []},
        {"ok": False, "data": {"items": []}},
        {"error": "maintenance", "products": []},
        {"error": "maintenance", "data": {"items": []}},
    ],
)
def test_a_refusal_beside_an_empty_list_does_not_say_that_all_is_sold(
    answer: dict[str, Any],
) -> None:
    body = json.dumps(answer).encode()
    for mode in ("full", "in_stock_only"):
        assert _refused(body, catalog_mode=mode) == ("invalid_payload", "not_success")
    honest = json.dumps({"success": True, "error": None, "products": []}).encode()
    assert not _read(honest, catalog_mode="in_stock_only").items
    remark = json.dumps({"error": "one product is hidden", "products": _numbered(1)}).encode()
    assert len(_read(remark).items) == 1


@pytest.mark.parametrize(
    "answer",
    [
        {"success": False, "message": "Too many requests"},
        {"error": "Too many requests"},
        {},
        {"data": None},
        {"data": {"id": "g-2", "title": "Group 2", "variants": None}},
        {"data": {"id": "g-2", "title": "Group 2"}},
    ],
)
def test_a_product_whose_details_were_refused_may_still_be_sold(answer: dict[str, Any]) -> None:
    """Its variants have ids of their own, so nothing else tells that they are missing."""
    groups = [{"id": f"g-{number}", "title": f"Group {number}"} for number in range(1, 7)]

    def fetch(*, url: str, **_: Any) -> UpstreamResponse:
        found: dict[str, Any] = {"data": groups, "meta": {"count": 6, "limit": 100, "offset": 0}}
        if (group := url.rpartition("/")[2]) != "list":
            found = {"data": {"id": group, "title": group, "variants": _numbered(int(group[2:]))}}
        return UpstreamResponse(
            status=200, body=json.dumps(answer if group == "g-2" else found).encode()
        )

    result = get_adapter("parent_detail_v1").fetch_catalog(
        _conn("parent_detail_v1", static_query=(("limit", "100"),)),
        fetcher=fetch,
        deadline=base.time.monotonic() + 45,
    )
    assert [item.product_id for item in result.items] == ["p-1", "p-3", "p-4", "p-5", "p-6"]
    assert result.skipped == 1 and result.has_gaps


# From an answer to the shop


@pytest.fixture
def owner(client: Client, db: Any) -> Client:
    user = User.objects.create_superuser("owner@example.test", phone="09120000177")
    client.force_login(user, backend=PASSWORD_BACKEND)
    return client


def _page(client: Client, name: str, *args: str) -> str:
    response = client.get(reverse(f"admin:{name}", args=args))
    assert response.status_code == 200
    return " ".join(response.content.decode().split())


@pytest.mark.parametrize("price", [None, "", "ask"])
def test_a_sold_out_offer_that_lost_its_price_stops_the_sale(
    suppliers: Suppliers, plan: Plan, price: Any  # noqa: F811
) -> None:
    offer = suppliers.says("main", 7, 5)
    _link(plan, offer)
    listed = suppliers.lists["main"]
    suppliers.lists["main"] = [{**listed[0], "price": price, "stock": 0}]
    suppliers.read("main")
    offer.refresh_from_db()
    assert offer.is_active and offer.price_amount == 7
    assert (offer.stock_status, offer.available) == ("out_of_stock", 0)
    assert not offer.stock_inferred_oos, "the supplier said so itself"
    assert (_now(plan), _state(plan)) == ((2_030_000, 0, "main"), supplier_watch.OUT_OF_STOCK)
    (told,) = SupplierItemChange.objects.filter(kind=SupplierItemChange.Kind.OUT_OF_STOCK)
    assert not told.inferred
    suppliers.lists["main"] = listed
    suppliers.read("main")
    assert _now(plan) == (2_030_000, 5, "main")


def test_a_plan_keeps_its_stock_while_its_offer_cannot_be_read(
    suppliers: Suppliers, plan: Plan, owner: Client  # noqa: F811
) -> None:
    offer = suppliers.says("main", 7, 5)
    _link(plan, offer)
    listed = suppliers.lists["main"]
    suppliers.lists["main"] = [*listed, *_numbered(2, 3, 4)]
    suppliers.read("main")

    suppliers.lists["main"] = [{**listed[0], "price": "ask"}, *_numbered(2, 3)]
    suppliers.read("main")
    offer.refresh_from_db()
    assert offer.is_active and offer.price_amount == 7
    assert (offer.stock_status, offer.available) == ("unknown", None)
    assert _now(plan) == (2_030_000, 5, "main")
    assert _state(plan) == supplier_watch.UNDECIDED

    summary = SupplierSnapshot.objects.get(key="main").last_diff_summary
    assert (summary["skipped"], summary["removed"], summary["out_of_stock"]) == (1, 1, 0)
    gone = SupplierItemChange.objects.get(kind=SupplierItemChange.Kind.REMOVED)
    assert gone.product_id == "p-4"
    said = "۱ محصول ناخوانا"
    assert said in _page(owner, "catalog_product_supplier")
    assert said in _page(owner, "catalog_product_supplier_detail", "main")

    suppliers.lists["main"] = [{**listed[0], "price": 8, "stock": 4}, *_numbered(2, 3)]
    suppliers.read("main")
    assert _now(plan) == (2_320_000, 4, "main")
    assert _state(plan) == supplier_watch.FROM_THE_FIRST
    assert said not in _page(owner, "catalog_product_supplier")


def test_what_a_first_list_could_not_read_is_shown_too(
    suppliers: Suppliers, owner: Client  # noqa: F811
) -> None:
    suppliers.says("main", 7, 5)
    SupplierSnapshot.objects.filter(key="main").delete()
    suppliers.lists["main"] = [*_numbered(*range(1, 10)), {"id": "a"}, {"id": "b"}]
    suppliers.read("main")
    assert "۲ محصول ناخوانا" in _page(owner, "catalog_product_supplier")


def test_with_a_gap_in_the_list_nothing_is_taken_for_gone(
    suppliers: Suppliers, plan: Plan  # noqa: F811
) -> None:
    offer = suppliers.says("main", 7, 5)
    _link(plan, offer)
    group = {"id": "g", "name": "Group", "variants": "soon"}
    suppliers.lists["main"] = [*_numbered(2, 3), group]
    suppliers.read("main")
    offer.refresh_from_db()
    assert offer.is_active and offer.stock_status == "unknown"
    assert _now(plan) == (2_030_000, 5, "main")
    assert not SupplierItemChange.objects.filter(kind=SupplierItemChange.Kind.REMOVED).exists()


def test_unread_products_are_not_a_drop_of_the_list(suppliers: Suppliers) -> None:  # noqa: F811
    suppliers.says("main", 7, 5)
    suppliers.lists["main"] = _numbered(*range(20))
    suppliers.read("main")
    broken = [{"id": f"p-{number}", "name": "Plan"} for number in range(2)]
    suppliers.lists["main"] = [*_numbered(*range(2, 10)), *broken]
    suppliers.read("main")
    row = SupplierSnapshot.objects.get(key="main")
    assert (row.last_error_code, row.item_count) == ("", 10)


# Trying again


class Clock:
    """The time of the adapters. A request costs what a test says, and a wait costs its length."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        self.waits: list[float] = []
        monkeypatch.setattr(base, "time", self)
        monkeypatch.setattr(base, "pause", self.pause)

    def monotonic(self) -> float:
        return self.now

    def pause(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


def _failure(status: int = 0, code: str = "upstream_error", detail: str = "") -> UpstreamResponse:
    return UpstreamResponse(status=status, error_code=code, detail=detail)


GOOD = UpstreamResponse(status=200, body=_list("flat_catalog_v1", _numbered(1)))


def _ask(clock: Clock, answers: list[UpstreamResponse], *, cost: float = 0.2) -> tuple[int, Any]:
    """How often the service was asked, and what came of it."""
    asked = 0

    def fetch(*, timeout: float, **_: Any) -> UpstreamResponse:
        nonlocal asked
        answer = answers[min(asked, len(answers) - 1)]
        asked += 1
        silent = min(timeout, base.SILENCE_TIMEOUT_SECONDS)
        clock.now += silent if answer.error_code == "timeout" else cost
        return answer

    try:
        outcome: Any = get_adapter("flat_catalog_v1").fetch_catalog(
            _conn(), fetcher=fetch, deadline=clock.now + base.TOTAL_FETCH_DEADLINE_SECONDS
        )
    except SupplierAdapterError as error:
        outcome = (error.code, error.detail)
    return asked, outcome


@pytest.mark.parametrize(
    "failure",
    [
        *[_failure(status) for status in (500, 502, 503, 504, 520, 521, 522, 523, 524)],
        *[_failure(detail=kind) for kind in ("dns", "refused", "reset", "tls", "network")],
        _failure(200, "incomplete_feed", "cut"),
    ],
    ids=lambda failure: failure.detail or str(failure.status),
)
def test_a_service_that_fails_twice_and_then_answers(clock: Clock, failure: Any) -> None:
    asked, result = _ask(clock, [failure, failure, GOOD])
    assert (asked, len(result.items), clock.waits) == (3, 1, [1, 3])

    asked, outcome = _ask(clock, [failure])
    assert asked == 3
    assert outcome == (failure.error_code, failure.detail or f"http:{failure.status}")


@pytest.mark.parametrize(
    "failure",
    [
        *[_failure(status) for status in (400, 404, 406, 410, 422, 501, 505)],
        _failure(401, "auth_failed"),
        _failure(403, "auth_failed"),
        _failure(429, "rate_limited"),
        _failure(302, "redirect_refused"),
        _failure(200, "invalid_payload", "too_large"),
        _failure(0, "invalid_config"),
    ],
    ids=lambda failure: f"{failure.status}-{failure.error_code}",
)
def test_an_answer_that_will_not_change_is_not_asked_for_again(clock: Clock, failure: Any) -> None:
    asked, outcome = _ask(clock, [failure, GOOD])
    assert (asked, outcome[0], clock.waits) == (1, failure.error_code, [])


def test_an_answer_may_take_nearly_all_of_the_time(clock: Clock) -> None:
    def fetch(*, timeout: float, **_: Any) -> UpstreamResponse:
        clock.now += min(timeout, 60)
        return GOOD if timeout > 60 else _failure(code="timeout", detail="timeout")

    deadline = clock.now + base.TOTAL_FETCH_DEADLINE_SECONDS
    result = get_adapter("flat_catalog_v1").fetch_catalog(_conn(), fetcher=fetch, deadline=deadline)
    assert len(result.items) == 1


def test_a_silent_service_is_asked_again_within_the_deadline(clock: Clock) -> None:
    late = _failure(code="timeout", detail="timeout")
    asked, result = _ask(clock, [late, GOOD])
    assert (asked, len(result.items)) == (2, 1)

    started = clock.now
    asked, outcome = _ask(clock, [late])
    assert (asked, outcome) == (3, ("timeout", "timeout"))
    assert clock.now - started <= base.TOTAL_FETCH_DEADLINE_SECONDS


def test_nothing_is_tried_again_when_no_time_is_left(clock: Clock) -> None:
    started = clock.now
    asked, outcome = _ask(clock, [_failure(503)], cost=37)
    assert (asked, outcome) == (2, ("upstream_error", "http:503"))
    assert clock.now - started == base.TOTAL_FETCH_DEADLINE_SECONDS


def test_a_catalog_of_many_pages_stays_within_one_deadline(clock: Clock) -> None:
    """Every page fails twice first. The tries of all of them share one deadline."""
    asked: dict[int, int] = {}

    def fetch(*, query_params: dict[str, Any] | None = None, **_: Any) -> UpstreamResponse:
        number = int((query_params or {}).get("page", 1))
        asked[number] = asked.get(number, 0) + 1
        clock.now += 1
        if asked[number] < 3:
            return _failure(503)
        answer = {"items": _numbered(number), "page": number, "pages": 20}
        return UpstreamResponse(status=200, body=json.dumps(answer).encode())

    started = clock.now
    with pytest.raises(SupplierAdapterError) as stopped:
        get_adapter("paginated_catalog_v1").fetch_catalog(
            _conn("paginated_catalog_v1"), fetcher=fetch, deadline=started + 45
        )
    assert stopped.value.detail in ("http:503", "timeout")
    assert 35 < clock.now - started <= 45
    assert sum(asked.values()) < 25, "20 pages of 3 tries each would have been 60 requests"


# The reason


def _http(body: bytes, *headers: str, status: str = "200 OK", length: bool = True) -> bytes:
    lines = [f"HTTP/1.1 {status}", "Content-Type: application/json", *headers]
    if length:
        lines.append(f"Content-Length: {len(body)}")
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + body


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A real HTTPS server beside the test, read by the shop's own fetcher."""
    certificate, key = _make_local_tls_cert(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    stops = []

    def start(answer: Callable[..., Any]) -> tuple[SupplierConnection, list[bytes]]:
        requests: list[bytes] = []
        writes_itself = answer.__code__.co_argcount == 2

        def handle(conn: ssl.SSLSocket) -> None:
            requests.append(conn.recv(8192))
            if writes_itself:
                answer(requests[-1], conn)
            else:
                conn.sendall(answer(requests[-1]))

        port, stop = _start_tls_server(certificate, key, handle)
        stops.append(stop)
        return _conn(url=f"https://127.0.0.1:{port}/api/products"), requests

    yield start
    for stop in stops:
        stop.set()


def _over_the_wire(conn: SupplierConnection) -> AdapterCatalogResult:
    return get_adapter(conn.adapter).fetch_catalog(
        conn,
        fetcher=supplier_feed.fetch_upstream_products,
        deadline=base.time.monotonic() + 20,
    )


ACCENTED = {"products": [{"id": 1, "name": "Café", "price": 5, "stock": 3}]}
PLAIN = json.dumps(ACCENTED, ensure_ascii=False)


@pytest.mark.parametrize(
    "answer",
    [
        _http(b"\xef\xbb\xbf" + PLAIN.encode()),
        _http(PLAIN.encode("utf-16")),
        _http(gzip.compress(PLAIN.encode()), "Content-Encoding: gzip"),
        _http(zlib.compress(PLAIN.encode()), "Content-Encoding: deflate"),
        _http(zlib.compress(PLAIN.encode(), wbits=-15), "Content-Encoding: deflate"),
        _http(PLAIN.encode(), "Content-Encoding: utf-8"),
        _http(PLAIN.encode(), "Content-Encoding: gzip"),
        _http(PLAIN.encode("latin-1"), "Content-Type: application/json; charset=ISO-8859-1"),
        _http(PLAIN.encode(), length=False),
        _http(
            b"%x\r\n%s\r\n0\r\n\r\n" % (len(PLAIN.encode()), PLAIN.encode()),
            "Transfer-Encoding: chunked",
            length=False,
        ),
    ],
    ids=[
        "bom",
        "utf-16",
        "gzip",
        "zlib",
        "deflate",
        "no packing",
        "not packed",
        "latin-1",
        "no length",
        "chunked",
    ],
)
def test_ordinary_ways_to_send_a_list(service: Any, answer: bytes) -> None:
    if b"ISO-8859-1" in answer:
        answer = answer.replace(b"Content-Type: application/json\r\n", b"")
    conn, _requests = service(lambda _request: answer)
    assert _over_the_wire(conn).items[0].name == "Café"


@pytest.mark.parametrize(
    "envelope",
    [
        {"products": {"0": _numbered(1)[0], "2": _numbered(2)[0]}},
        {"products": _numbered(1, 2), "meta": [], "pagination": []},
        {"products": _numbered(1, 2), "page": 0, "has_more": 0, "count": 2},
        {"products": [{"id": "g", "name": "G", "variants": _numbered(1, 2)}], "total": 2},
    ],
    ids=["filtered in PHP", "empty in PHP", "counted from 0", "plans counted"],
)
def test_ordinary_shapes_of_a_list(envelope: dict[str, Any]) -> None:
    assert len(_read(json.dumps(envelope).encode()).items) == 2


def test_the_list_is_asked_for_packed(service: Any) -> None:
    """Over a slow road the same list takes a tenth of the time. A service that cannot pack it
    sends it as it is."""

    def answer(request: bytes) -> bytes:
        packed = gzip.compress(PLAIN.encode())
        if b"accept-encoding: gzip\r\n" in request.lower():
            return _http(packed, "Content-Encoding: gzip")
        return _http(b"", status="406 Not packed")

    conn, _requests = service(answer)
    assert _over_the_wire(conn).items[0].name == "Café"


PACKED = gzip.compress(PLAIN.encode())


@pytest.mark.parametrize(
    "packed_badly",
    [
        _http(PACKED, f"Content-Length: {len(PLAIN.encode())}", length=False),
        _http(PACKED),
        _http(gzip.compress(PACKED), "Content-Encoding: gzip"),
        _http(gzip.compress(PLAIN.encode()[:20]) + gzip.compress(b"x"), "Content-Encoding: gzip"),
        _http(PACKED, "Content-Encoding: gzip", "Content-Encoding: gzip"),
        _http(PACKED[:20] + b"?" * 30, "Content-Encoding: gzip"),
    ],
    ids=["length of the plain list", "not said", "twice", "in two parts", "said twice", "broken"],
)
def test_a_service_that_packs_badly_is_asked_for_the_plain_list(
    service: Any, packed_badly: bytes
) -> None:
    conn, requests = service(
        lambda request: (
            packed_badly if b"gzip" in request.lower() else _http(PLAIN.encode(), status="200 OK")
        )
    )
    assert _over_the_wire(conn).items[0].name == "Café"
    assert len(requests) == 2


def test_a_slow_list_is_waited_for_and_a_silent_service_is_not(
    service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supplier_feed, "SILENCE_TIMEOUT_SECONDS", 1.0)
    whole = _http(PLAIN.encode())
    piece = len(whole) // 5 + 1

    def slowly(_request: bytes, conn: ssl.SSLSocket) -> None:
        for start in range(0, len(whole), piece):
            conn.sendall(whole[start : start + piece])
            base.time.sleep(0.4)

    conn, requests = service(slowly)
    begun = base.time.monotonic()
    assert len(_over_the_wire(conn).items) == 1
    assert (len(requests), base.time.monotonic() - begun > 1.5) == (1, True)

    def silent_once(_request: bytes, conn: ssl.SSLSocket) -> None:
        if len(requests) == 1:
            base.time.sleep(2)
        else:
            conn.sendall(whole)

    conn, requests = service(silent_once)
    assert len(_over_the_wire(conn).items) == 1
    assert len(requests) == 2


def test_a_read_ends_well_before_its_claim_does() -> None:
    """Whatever is read after the claim is thrown away, and a deploy waits two minutes for it."""
    longest = base.TOTAL_FETCH_DEADLINE_SECONDS + base.BALANCE_FETCH_TIMEOUT_SECONDS
    assert longest + 30 <= supplier_feed.CLAIM_TTL_SECONDS <= 120


def test_a_packed_answer_is_held_to_the_same_limits(service: Any) -> None:
    bomb = gzip.compress(b" " * (base.MAX_RESPONSE_BYTES + 1))
    conn, requests = service(lambda _request: _http(bomb, "Content-Encoding: gzip"))
    with pytest.raises(SupplierAdapterError) as refused:
        _over_the_wire(conn)
    assert (refused.value.code, refused.value.detail) == ("invalid_payload", "too_large")
    assert len(requests) == 1

    half = gzip.compress(PLAIN.encode())[:-12]
    conn, requests = service(lambda _request: _http(half, "Content-Encoding: gzip"))
    with pytest.raises(SupplierAdapterError) as refused:
        _over_the_wire(conn)
    assert (refused.value.code, refused.value.detail) == ("incomplete_feed", "cut")
    assert len(requests) == 3


def test_a_service_that_only_answers_to_any_type(service: Any) -> None:
    conn, _requests = service(
        lambda request: (
            _http(PLAIN.encode()) if b"*/*" in request else _http(b"", status="406 No")
        )
    )
    assert len(_over_the_wire(conn).items) == 1


@pytest.mark.parametrize(
    ("location", "followed"),
    [
        ("/api/products/", True),
        ("http://127.0.0.1/api/products/", True),
        ("/api/products", False),
        ("/api/other/", False),
        ("/login", False),
        ("//elsewhere.example/api/products/", False),
        ("https://elsewhere.example/api/products/", False),
        ("https://127.0.0.1:1/api/products/", False),
        ("https://[bad/api/products/", False),
        ("", False),
    ],
)
def test_only_a_missing_slash_is_followed(service: Any, location: str, followed: bool) -> None:
    conn, requests = service(
        lambda request: (
            _http(PLAIN.encode())
            if request.startswith(b"GET /api/products/ ")
            else _http(b"", f"Location: {location}", status="301 Moved")
        )
    )
    if followed:
        assert len(_over_the_wire(conn).items) == 1
        assert len(requests) == 2
        return
    with pytest.raises(SupplierAdapterError) as refused:
        _over_the_wire(conn)
    assert (refused.value.code, refused.value.detail) == ("redirect_refused", "http:301")
    assert len(requests) == 1


@pytest.mark.parametrize("second", ["/api/products", "/api/products/"])
def test_a_service_that_never_stops_moving(service: Any, second: str) -> None:
    conn, requests = service(
        lambda request: _http(
            b"",
            "Location: " + (second if b"/api/products/ " in request else "/api/products/"),
            status="308 Moved",
        )
    )
    with pytest.raises(SupplierAdapterError) as refused:
        _over_the_wire(conn)
    assert refused.value.code == "redirect_refused"
    assert len(requests) == 2


def _kind(url: str) -> tuple[str, str]:
    found = supplier_feed.fetch_upstream_products(
        url=url, header_name="X-Api-Key", api_key=KEY, timeout=10
    )
    return found.error_code, found.detail


def test_the_kind_of_a_failed_connection(service: Any) -> None:
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    assert _kind(f"https://127.0.0.1:{port}/list") == ("upstream_error", "refused")
    assert _kind("https://nobody.invalid/list") == ("upstream_error", "dns")

    conn, _requests = service(lambda _request: b"")
    assert _kind(conn.products_url) == ("upstream_error", "reset")
    conn, _requests = service(lambda _request: b"SSH-2.0 hello\r\n\r\n")
    assert _kind(conn.products_url) == ("upstream_error", "not_http")
    conn, _requests = service(lambda _request: _http(b"\x8b\x03\x80packed", "Content-Encoding: br"))
    assert _kind(conn.products_url) == ("invalid_payload", "encoding")


@pytest.mark.parametrize(
    ("certificate", "trusted", "reason"),
    [
        ({"lasts": timedelta(minutes=-1)}, True, "tls_expired"),
        ({"address": "127.0.0.2"}, True, "tls_name"),
        ({}, False, "tls_issuer"),
    ],
)
def test_what_is_wrong_with_a_certificate(
    certificate: dict[str, Any],
    trusted: bool,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    path, key = _make_local_tls_cert(tmp_path, **certificate)
    monkeypatch.setenv("SSL_CERT_FILE", str(path if trusted else tmp_path / "nobody.pem"))
    asked: list[Any] = []
    port, stop = _start_tls_server(path, key, asked.append)
    try:
        assert _kind(f"https://127.0.0.1:{port}/list") == ("upstream_error", reason)
    finally:
        stop.set()
    assert not asked, "the key is never sent over a connection that is not safe"


@pytest.mark.parametrize(
    ("hello", "reason"), [(b"", "reset"), (b"HTTP/1.1 400 Bad Request\r\n\r\n", "tls")]
)
def test_a_connection_that_never_becomes_a_secure_one(hello: bytes, reason: str) -> None:
    """A network that blocks an address cuts the handshake or answers it with a page of its own.
    Neither says anything about the supplier's certificate."""

    def answer() -> None:
        conn, _address = listener.accept()
        with conn:
            conn.recv(8192)
            conn.sendall(hello)

    with socket.create_server(("127.0.0.1", 0)) as listener:
        threading.Thread(target=answer, daemon=True).start()
        port = listener.getsockname()[1]
        assert _kind(f"https://127.0.0.1:{port}/list") == ("upstream_error", reason)


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        (b"<!doctype html><title>Sign in</title>", "html"),
        (b"soon", "not_json"),
        (b"", "not_json"),
        (b'{"message": "hello"}', "no_list"),
        (b'{"success": false, "message": "no such key"}', "not_success"),
        (b'"text"', "no_list"),
        (json.dumps({"products": _numbered(1), "total": 5}).encode(), "count"),
        (json.dumps({"products": _numbered(1), "has_more": True}).encode(), "paging"),
        (json.dumps({"products": _numbered(1), "currency": "dollars!"}).encode(), "field:currency"),
        (
            json.dumps({"products": _numbered(1), "exchange_rate": 5}).encode(),
            "field:exchange_rate",
        ),
    ],
)
def test_why_an_answer_was_refused(body: bytes, detail: str) -> None:
    assert _refused(body)[1] == detail


def test_the_reason_never_repeats_the_answer(service: Any) -> None:
    """Codes of our own only, whatever the service puts in the places a reason is read from."""
    leak = f"{KEY} https://supplier.example/{KEY}"
    answers = [
        _http(b"", f"Location: https://elsewhere.example/{KEY}", status=f"302 {leak}"),
        _http(leak.encode(), status=f"500 {leak}"),
        _http(leak.encode(), f"Content-Encoding: {leak}"),
        _http(leak.encode()),
        _http(json.dumps({"products": [{"id": KEY}]}).encode()),
        _http(json.dumps({"products": _numbered(1), "currency": leak}).encode()),
        _http(leak.encode(), f"Content-Length: {leak}", length=False),
        leak.encode() + b"\r\n\r\n",
    ]
    for answer in answers:
        conn, _requests = service(lambda _request, answer=answer: answer)
        with pytest.raises(SupplierAdapterError) as refused:
            _over_the_wire(conn)
        said = f"{refused.value.code} {refused.value.detail} {refused.value}"
        assert re.fullmatch(r"[a-z0-9_:/ ]+", said) and "supplier.example" not in said
        assert KEY not in said and "secret-test" not in said


def test_every_reason_has_a_sentence_of_its_own() -> None:
    details = [
        *[f"http:{status}" for status in (301, 400, 401, 403, 404, 422, 500, 503, 524)],
        *[code for code in supplier_feed.ERROR_DETAILS if not code.startswith("http:")],
        "field:currency",
        "field:agent",
    ]
    general = {str(text) for text in supplier_feed.ERROR_MESSAGES.values()}
    for detail in details:
        if detail == "repeated":
            detail = "skipped:3/9 repeated"
        elif detail == "skipped":
            detail = "skipped:14/40 field:price"
        elif detail == "field":
            detail = "field:exchange_rate"
        said = supplier_feed.explain_error("upstream_error", detail)
        assert said not in general and "%" not in said, detail
        assert not re.search(r"[0-9]", said), "numbers are written as the panel writes them"
    assert "۴۰" in supplier_feed.explain_error("invalid_payload", "skipped:14/40 field:price")
    assert supplier_feed.explain_error("timeout") == supplier_feed.error_message("timeout")
    assert supplier_feed.explain_error("upstream_error", "unheard:of") in general
    waiting = supplier_feed.explain_error("rate_limited", "http:429", wait_seconds=120)
    assert "۲ دقیقه" in waiting


def test_the_exact_reason_is_kept_shown_and_cleared(
    suppliers: Suppliers, owner: Client  # noqa: F811
) -> None:
    suppliers.says("main", 7, 5)
    suppliers.lists["main"] = _failure(503)
    suppliers.read("main")
    row = SupplierSnapshot.objects.get(key="main")
    assert (row.last_error_code, row.last_error_detail) == ("upstream_error", "http:503")

    said = supplier_feed.explain_error("upstream_error", "http:503")
    assert "۵۰۳" in said and "تأمین‌کننده" in said
    assert said in _page(owner, "catalog_product_supplier")
    assert said in _page(owner, "catalog_product_supplier_detail", "main")
    (status,) = owner.get(reverse("admin:catalog_product_supplier_status")).json()["suppliers"]
    assert status["last_error_message"] == status["job"]["error_message"] == said

    printed = StringIO()
    call_command("supplier_catalog", "read", "--supplier", "main", stdout=printed)
    assert f"[upstream_error] [http:503] {said}" in printed.getvalue()
    SupplierSnapshot.objects.update(last_attempted_at=None)
    with pytest.raises(CommandError, match=r"\[upstream_error\] \[http:503\]") as failed:
        call_command("supplier_catalog", "refresh", "--supplier", "main")
    assert said in str(failed.value)
    SupplierSnapshot.objects.update(last_attempted_at=None)
    printed = StringIO()
    call_command("supplier_catalog", "refresh", "--supplier", "all", stdout=printed)
    assert said in printed.getvalue()

    suppliers.says("main", 7, 5)
    row.refresh_from_db()
    assert (row.last_error_code, row.last_error_detail) == ("", "")


def test_a_failure_of_ours_does_not_keep_the_reason_of_another(
    suppliers: Suppliers, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    suppliers.says("main", 7, 5)
    suppliers.lists["main"] = _failure(503)
    suppliers.read("main")
    monkeypatch.setattr(
        "apps.catalog.supplier_queue.execute_supplier_refresh_job",
        lambda _job: (_ for _ in ()).throw(ConnectionError()),
    )
    SupplierSnapshot.objects.update(last_attempted_at=None)
    with pytest.raises(supplier_feed.SupplierFeedError):
        supplier_feed.enqueue_supplier_refresh("main")
    row = SupplierSnapshot.objects.get(key="main")
    assert (row.last_error_code, row.last_error_detail) == ("queue_unavailable", "")


def test_an_old_cancelled_refresh_still_says_what_happened() -> None:
    said = supplier_feed.error_message("watch_paused")
    assert "لغو شد" in said and said != supplier_feed.error_message("upstream_error")


def test_a_saved_list_is_what_was_read(suppliers: Suppliers) -> None:  # noqa: F811
    """Optional fields that were unusable are saved as what they were read as."""
    suppliers.says(
        "main", 7.123456, -4, min_quantity=0, max_quantity=-1, sold="x", description=["a"]
    )
    offer = SupplierItem.objects.get()
    assert str(offer.price_amount) == "7.1235"
    assert (offer.stock_status, offer.available, offer.sold) == ("out_of_stock", 0, 0)
    assert (offer.min_quantity, offer.max_quantity, offer.description) == (1, None, "")


@pytest.mark.parametrize(
    "text",
    [
        "warranty" + "\u00a0" * 6_000 + "1",
        "no warranty for a" + " " * 2_500 + "1",
        "warranty" + "\n" * 6_000 + "1",
        "." * 19_900 + "x",
    ],
    ids=["gap", "denied-gap", "empty-lines", "dots"],
)
def test_the_warranty_of_an_odd_text_is_found_as_fast_as_any(text: str) -> None:
    started = time.process_time()
    found = supplier_feed.resolve_warranty("Canva Pro", f"30 days warranty\n{text}")
    assert time.process_time() - started < 1
    assert "30 days warranty" in found.summary


def test_wide_gaps_in_a_text_part_its_lines_as_before() -> None:
    gap = " " * 30
    found = supplier_feed.resolve_warranty(
        "Canva Pro", f"Warranty:{gap}30 days{gap}\n{gap}No warranty for{gap}password changes"
    )
    assert (found.bucket, found.min_days) == ("conditional", 30)


def test_marks_that_never_close_are_read_as_fast_as_any() -> None:
    started = time.process_time()
    assert clean_markup_text("<" * 100_000 + "a") == "<" * 100_000 + "a"
    assert time.process_time() - started < 1
    assert clean_markup_text("5 < 7 <b>days</b><br/>full") == "5 < 7 days\nfull"


@pytest.mark.django_db(transaction=True)
def test_long_texts_are_read_before_the_supplier_is_locked(
    suppliers: Suppliers, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """Whoever saves a rate, and the minute's check, wait for that lock."""
    resolve, locked = supplier_feed.resolve_warranty, []

    def watched(*args: Any, **kwargs: Any) -> Any:
        locked.append(connection.in_atomic_block)
        return resolve(*args, **kwargs)

    monkeypatch.setattr(supplier_feed, "resolve_warranty", watched)
    assert suppliers.says("main", 7, 5, description="30 days warranty").warranty_min_days == 30
    assert locked == [False]


@pytest.mark.parametrize(
    ("sent", "read"),
    [
        (f"&#{'9' * 5_000};Netflix &amp; more &#65;", "Netflix & more A"),
        # Taking the short one out must not join the rest into a longer one.
        (f"Netflix &#&#123456789;{'9' * 5_000};", f"Netflix &# {'9' * 5_000};"),
    ],
)
def test_a_character_code_of_thousands_of_digits_is_no_character(sent: str, read: str) -> None:
    name = _one("flat_catalog_v1", name=sent, description=sent).name
    assert name and read.startswith(name)
    assert supplier_feed.readable_description(sent).strip().startswith(name)


@pytest.mark.parametrize(
    ("error", "code"),
    [(ValueError("unforeseen"), "invalid_payload"), (BlockingIOError(), "upstream_error")],
)
def test_a_refresh_that_breaks_down_fails_at_once_with_a_reason(
    suppliers: Suppliers, monkeypatch: pytest.MonkeyPatch, error: Exception, code: str  # noqa: F811
) -> None:
    suppliers.says("main", 7, 5)

    def breaks(**_: Any) -> UpstreamResponse:
        raise error

    monkeypatch.setattr(supplier_feed, "fetch_upstream_products", breaks)
    suppliers.read("main")
    row, job = SupplierSnapshot.objects.get(), SupplierRefreshJob.objects.latest("pk")
    assert (row.last_error_code, row.refresh_token, row.consecutive_failures) == (code, "", 1)
    assert (job.status, job.error_code) == ("failed", code)


def test_a_balance_that_breaks_down_costs_no_list(
    suppliers: Suppliers, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    suppliers.says("main", 7, 5)
    connection_of_main = suppliers.settings.SUPPLIER_CONNECTIONS["main"]
    connection_of_main["balance_url"] = "https://supplier.example/balance"
    answer = supplier_feed.fetch_upstream_products

    def breaks(*, url: str, **rest: Any) -> UpstreamResponse:
        if url.endswith("/balance"):
            raise ValueError("unforeseen")
        return answer(url=url, **rest)

    monkeypatch.setattr(supplier_feed, "fetch_upstream_products", breaks)
    suppliers.read("main")
    row = SupplierSnapshot.objects.get()
    assert (row.last_error_code, row.wallet_error_code) == ("", "invalid_payload")
