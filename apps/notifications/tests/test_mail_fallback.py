import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core import mail
from django.db import connection
from django.utils import timezone
from time_machine import travel

from apps.core.telegram import TelegramError
from apps.notifications import services
from apps.notifications.models import Notification
from apps.notifications.tests.test_telegram_messages import (
    linked,
    placed,
)
from apps.notifications.tests.test_telegram_messages import (
    telegram as telegram,
)
from apps.orders.tests.test_lifecycle_concurrency import in_connection

pytestmark = pytest.mark.django_db(transaction=True)


def enqueue(buyer, plan, *, name="input_reminder", has_link=True):
    if has_link:
        linked(buyer)
    services.enqueue_event(name, 74, placed(buyer, plan).pk)
    return Notification.objects.get(template_name=name, channel="email")


def test_unlinked_buyer_receives_the_48_hour_email(buyer, plan, telegram):
    row = enqueue(buyer, plan, has_link=False)
    assert row.status == "pending"
    assert not Notification.objects.filter(channel="telegram").exists()


def test_refund_email_does_not_wait_for_telegram(buyer, plan, telegram):
    row = enqueue(buyer, plan, name="item_refunded")
    assert row.status == "pending"
    assert Notification.objects.filter(template_name="item_refunded", channel="telegram").exists()


@pytest.mark.parametrize("name", ["input_reminder", "item_refunded"])
def test_a_telegram_render_failure_never_costs_the_email(buyer, plan, telegram, monkeypatch, name):
    real = services.render_to_string

    def broken(template, *args, **kwargs):
        if template.startswith("telegram/"):
            raise ValueError("telegram template broke")
        return real(template, *args, **kwargs)

    monkeypatch.setattr(services, "render_to_string", broken)
    row = enqueue(buyer, plan, name=name)
    assert row.status == "pending"
    assert not Notification.objects.filter(channel="telegram").exists()


def test_telegram_success_before_the_deadline_retires_mail(buyer, plan, telegram):
    row = enqueue(buyer, plan)
    assert row.status == "held"
    assert services.send_due_notifications() == 0
    assert services.send_due_telegram() == 1
    row.refresh_from_db()
    assert row.status == "skipped"
    with travel(timezone.now() + timedelta(minutes=16), tick=False):
        assert services.release_due_fallbacks() == 0
        assert services.send_due_notifications() == 0


@pytest.mark.parametrize("release_first", [True, False])
def test_the_fallback_releases_at_15_minutes_once(buyer, plan, telegram, release_first):
    with travel(timezone.now(), tick=False):
        row = enqueue(buyer, plan)
        deadline = row.next_attempt_at
        assert deadline == timezone.now() + timedelta(minutes=15)
    with travel(deadline - timedelta(microseconds=1), tick=False):
        assert services.release_due_fallbacks() == 0
        row.refresh_from_db()
        assert row.status == "held"
    with travel(deadline, tick=False):
        if release_first:
            assert services.release_due_fallbacks() == 1
        assert services.send_due_telegram() == 1
        assert services.release_due_fallbacks() == 0
        row.refresh_from_db()
        assert row.status == "pending"
        assert services.send_due_notifications() >= 1
        row.refresh_from_db()
        assert row.status == "sent"
        assert sum(message.subject == row.subject for message in mail.outbox) == 1


@pytest.mark.parametrize("error, attempts", [(403, 0), (502, 5)])
def test_terminal_failure_releases_mail_early(buyer, plan, telegram, error, attempts):
    row = enqueue(buyer, plan)
    Notification.objects.filter(channel="telegram").update(attempts=attempts)
    telegram.error = TelegramError(error)
    assert services.send_due_telegram() == 0
    row.refresh_from_db()
    assert row.status == "pending"
    assert row.next_attempt_at < row.created_at + timedelta(minutes=15)


def test_temporary_failure_keeps_mail_held(buyer, plan, telegram):
    row = enqueue(buyer, plan)
    telegram.error = TelegramError(502)
    services.send_due_telegram()
    row.refresh_from_db()
    assert row.status == "held"


def test_the_deadline_and_an_in_flight_telegram_success_release_only_once(
    buyer, plan, telegram, monkeypatch
):
    row = enqueue(buyer, plan)
    started, finish = threading.Event(), threading.Event()

    def send(*args, **kwargs):
        started.set()
        assert finish.wait(timeout=10)
        return {"message_id": 1}

    monkeypatch.setattr(services.telegram, "send_message", send)
    with travel(row.next_attempt_at, tick=False), ThreadPoolExecutor() as pool:
        future = pool.submit(in_connection, queue.Queue(), services.send_due_telegram)
        try:
            assert started.wait(timeout=10)
            assert services.release_due_fallbacks() == 0
        finally:
            finish.set()
        assert future.result(timeout=10) == 1
        assert services.release_due_fallbacks() == 0
    row.refresh_from_db()
    assert row.status == "pending"


@pytest.mark.parametrize(
    "chat_status, expected", [("pending", "held"), ("sent", "skipped"), ("failed", "pending")]
)
def test_migration_of_queued_pairs(buyer, plan, telegram, chat_status, expected):
    row = enqueue(buyer, plan)
    chat = Notification.objects.get(channel="telegram")
    Notification.objects.filter(pk=row.pk).update(status="pending")
    Notification.objects.filter(pk=chat.pk).update(status=chat_status)
    migration = import_module("apps.notifications.migrations.0008_hold_email_fallbacks")
    migration.hold_existing_fallbacks(apps, SimpleNamespace(connection=connection))
    row.refresh_from_db()
    assert row.status == expected
    if expected == "held":
        assert row.next_attempt_at == chat.created_at + timedelta(minutes=15)
