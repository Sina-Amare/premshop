"""The alarm outside hears from the panel's own facts whether the automatic work goes on."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO

import pytest
import time_machine
from django.core.management import call_command
from django.utils import timezone

from apps.catalog import supplier_feed
from apps.core import workers
from apps.orders import work
from apps.orders.models import UnpaidExpirySweep

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def connected(monkeypatch):
    monkeypatch.setattr(supplier_feed, "configured_connections", lambda: {"first": object()})


def swept() -> None:
    UnpaidExpirySweep.objects.create(
        pk=1, last_success_at=timezone.now(), processed_count=0, overdue_count=0
    )


def asked() -> list[str]:
    out = StringIO()
    call_command("check_automatic_work", stdout=out)
    return out.getvalue().split()


def test_nothing_is_said_while_everything_runs():
    swept()
    workers.mark_seen(workers.ORDERS)
    workers.mark_seen(workers.SUPPLIERS)
    assert asked() == []


def test_a_program_that_is_off_is_named_and_the_check_it_runs_is_not():
    with time_machine.travel(timezone.now(), tick=False) as clock:
        swept()
        workers.mark_seen(workers.ORDERS)
        workers.mark_seen(workers.SUPPLIERS)
        clock.shift(work.EXPIRY_CHECK_LIMIT + timedelta(seconds=1))
        assert asked() == ["worker", "supplier-worker"]


def test_a_check_that_fails_while_its_program_runs_is_named_by_itself():
    with time_machine.travel(timezone.now(), tick=False) as clock:
        swept()
        clock.shift(work.EXPIRY_CHECK_LIMIT + timedelta(seconds=1))
        workers.mark_seen(workers.ORDERS)
        workers.mark_seen(workers.SUPPLIERS)
        assert asked() == ["unpaid-orders"]


def test_a_shop_that_reads_no_suppliers_list_has_nothing_off_there(monkeypatch):
    monkeypatch.setattr(supplier_feed, "configured_connections", dict)
    swept()
    workers.mark_seen(workers.ORDERS)
    assert asked() == []
