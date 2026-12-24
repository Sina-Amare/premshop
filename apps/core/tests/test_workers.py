"""Whether a background program counts as off, warming up or running, and the traces it leaves."""

from __future__ import annotations

import subprocess
import sys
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


FAILING_TASK = """
import logging, sys
from unittest import mock
import django
from django.core.management import call_command

def run(consumer):
    try:
        raise ValueError("https://shop.test/track/PRIVATE/")
    except ValueError:
        logging.getLogger("huey").exception("task failed")

django.setup()
# Clearing old locks is the one step of a start that needs a running Redis.
with mock.patch("huey.consumer.Consumer.run", run), mock.patch("huey.api.Huey.flush_locks"):
    call_command(sys.argv[1])
"""


@pytest.mark.parametrize("program", ["run_huey", "run_supplier_huey"])
def test_a_program_logs_each_line_once_and_without_private_links(
    settings: Any, program: str
) -> None:
    """In a process of its own: the command sets up its log while it starts."""
    done = subprocess.run(  # noqa: S603 this file's own code
        [sys.executable, "-c", FAILING_TASK, program],
        cwd=settings.BASE_DIR,
        check=True,
        capture_output=True,
        text=True,
    )
    assert done.stderr.count("task failed") == 1, done.stderr
    assert "PRIVATE" not in done.stderr
    # scripts/deploy.py looks for this word to tell a worker that fails.
    assert "Traceback" in done.stderr
