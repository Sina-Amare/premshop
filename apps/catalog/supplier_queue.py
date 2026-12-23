"""Isolated Huey queue and background tasks for read-only supplier catalog refreshes.

Runs on its own Redis/SQLite queue (`settings.SUPPLIER_HUEY`) consumed by
`manage.py run_supplier_huey` so slow supplier refreshes never block Telegram
polling, order notifications, or unpaid order sweeps on the main worker.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

from django.conf import settings
from django.db import close_old_connections
from huey import crontab
from huey.utils import load_class

from apps.core import workers


def _build_supplier_huey() -> Any:
    raw = getattr(settings, "SUPPLIER_HUEY", None)
    if raw is None:
        raw = getattr(settings, "HUEY", {})
    if not isinstance(raw, dict):
        return raw
    cfg = dict(raw)
    name = cfg.pop("name", "premshop_suppliers")
    backend_path = cfg.pop("huey_class", "huey.RedisHuey")
    conn_kwargs = cfg.pop("connection", {})
    cfg.pop("consumer", None)
    cfg.setdefault("immediate", False)
    cfg.update(conn_kwargs)
    backend_cls = load_class(backend_path)
    return backend_cls(name, **cfg)


SUPPLIER_HUEY = _build_supplier_huey()
workers.leave_traces(SUPPLIER_HUEY, workers.SUPPLIERS)


def _close_db(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def inner(*args: Any, **kwargs: Any) -> Any:
        if not SUPPLIER_HUEY.immediate:
            close_old_connections()
        try:
            return fn(*args, **kwargs)
        finally:
            if not SUPPLIER_HUEY.immediate:
                close_old_connections()

    return inner


def supplier_db_task(*args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Any]:
    def decorator(fn: Callable[..., Any]) -> Any:
        wrapped = SUPPLIER_HUEY.task(*args, **kwargs)(_close_db(fn))
        wrapped.call_local = fn
        return wrapped

    return decorator


def supplier_db_periodic_task(*args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Any]:
    def decorator(fn: Callable[..., Any]) -> Any:
        wrapped = SUPPLIER_HUEY.periodic_task(*args, **kwargs)(_close_db(fn))
        wrapped.call_local = fn
        return wrapped

    return decorator


@supplier_db_task()
def execute_supplier_refresh_job(job_id: int) -> None:
    from apps.catalog import supplier_feed

    supplier_feed.run_supplier_refresh_job(job_id)


@supplier_db_periodic_task(crontab(minute="*"))
def reconcile_stalled_supplier_jobs() -> int:
    from apps.catalog import supplier_feed

    return supplier_feed.reconcile_stalled_jobs()


@supplier_db_task()
def deliver_supplier_alerts() -> int:
    from apps.catalog import supplier_watch

    return supplier_watch.deliver_due_supplier_alerts()


@supplier_db_periodic_task(crontab(minute="*"))
def run_supplier_watch_tick() -> dict[str, int]:
    from apps.catalog import supplier_watch

    queued = supplier_watch.enqueue_due_linked_refreshes()
    alerts_created = supplier_watch.evaluate_periodic_watch_conditions()
    recovered = supplier_watch.reconcile_stalled_alerts()
    delivered = supplier_watch.deliver_due_supplier_alerts()
    return {
        "queued": len(queued),
        "alerts_created": alerts_created,
        "recovered": recovered,
        "delivered": delivered,
    }


@supplier_db_periodic_task(crontab(hour="3", minute="30"))
def clean_supplier_history() -> int:
    from apps.catalog import supplier_feed

    return supplier_feed.purge_old_history()
