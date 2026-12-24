"""Whether a background program counts as off, warming up or running, and the traces it leaves."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

import pytest
from django.core.cache import cache
from huey.contrib.djhuey import HUEY
from redis.exceptions import ConnectionError as RedisConnectionError
from time_machine import travel

from apps.catalog.supplier_queue import SUPPLIER_HUEY, reconcile_stalled_supplier_jobs
from apps.core import workers
from apps.orders.tasks import sweep_unpaid_orders

NOW = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
LONGEST_SILENCE = timedelta(minutes=3)
SECOND = timedelta(seconds=1)


def test_a_program_is_off_after_three_minutes_of_silence_or_when_nobody_ever_saw_it() -> None:
    with travel(NOW, tick=False):
        workers.mark_seen(workers.ORDERS)
    lately, too_long = NOW + LONGEST_SILENCE, NOW + LONGEST_SILENCE + SECOND
    assert workers.state(workers.ORDERS, at=lately) == workers.State(is_off=False, last_seen=NOW)
    assert workers.state(workers.ORDERS, at=too_long) == workers.State(is_off=True, last_seen=NOW)
    cache.clear()
    assert workers.state(workers.ORDERS, at=NOW) == workers.State(is_off=True, last_seen=None)


def test_a_program_warms_up_only_in_its_first_minutes() -> None:
    with travel(NOW, tick=False):
        workers.mark_started(workers.ORDERS)
    assert not workers.is_off(workers.ORDERS, at=NOW)
    assert workers.is_warming_up(workers.ORDERS, at=NOW + LONGEST_SILENCE)
    assert not workers.is_warming_up(workers.ORDERS, at=NOW + LONGEST_SILENCE + SECOND)
    # One that has been at work for hours is on, and has no such excuse.
    cache.clear()
    workers.mark_seen(workers.ORDERS)
    assert not workers.is_off(workers.ORDERS) and not workers.is_warming_up(workers.ORDERS)


def test_two_databases_on_one_redis_do_not_answer_for_each_other(settings: Any) -> None:
    workers.mark_seen(workers.ORDERS)
    settings.HUEY = {**settings.HUEY, "name": "another_database"}
    assert workers.is_off(workers.ORDERS)


def test_a_cache_that_does_not_answer_never_calls_a_program_off_or_stops_its_tasks() -> None:
    down = RedisConnectionError("refused")
    with (
        mock.patch("django.core.cache.cache.get", side_effect=down),
        mock.patch("django.core.cache.cache.set", side_effect=down),
    ):
        workers.mark_started(workers.ORDERS)
        assert workers.state(workers.ORDERS) == workers.State(is_off=False, last_seen=None)
        assert not workers.is_warming_up(workers.ORDERS)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "queue,task,program,other",
    [
        (HUEY, sweep_unpaid_orders, workers.ORDERS, workers.SUPPLIERS),
        (SUPPLIER_HUEY, reconcile_stalled_supplier_jobs, workers.SUPPLIERS, workers.ORDERS),
    ],
)
def test_each_program_leaves_its_own_trace_when_it_starts_and_with_every_task(
    queue: Any, task: Any, program: str, other: str
) -> None:
    """Without the trace every page would call a program off that runs."""
    cache.clear()
    [(worker, _thread)] = queue.create_consumer(workers=1).worker_threads
    worker.initialize()
    assert workers.is_warming_up(program) and not workers.is_off(program)
    cache.clear()
    task()
    queue.execute(queue.dequeue())
    assert not workers.is_off(program) and not workers.is_warming_up(program)
    assert workers.is_off(other)
