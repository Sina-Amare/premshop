"""The word to the owner when one account opens the details of many orders in a row."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
import time_machine
from django.core import mail
from django.core.cache import cache
from django.db import connection
from huey.contrib.djhuey import HUEY

from apps.accounts.models import User
from apps.core import telegram
from apps.orders import access_alert, services
from apps.orders.models import CredentialAccessLog
from apps.orders.tasks import report_many_openings
from apps.orders.tests.test_delivery import NOTE, VALUE, deliver, queued
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("many_orders")]

# 14:30 in Tehran on the 4th of Dey.
NOW = datetime(2026, 12, 25, 11, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def told(settings, monkeypatch) -> list[tuple[int, str]]:
    """Both channels set, Telegram's messages kept here and the emails in the outbox."""
    settings.TELEGRAM_BOT_TOKEN = "123456:TESTTOKEN_abcdefghijklmnopqrstuvwxyz0123"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = -100987
    settings.OPERATOR_ALERT_EMAIL = "ops@example.test"
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-01"
    sent: list[tuple[int, str]] = []
    monkeypatch.setattr(
        telegram, "send_message", lambda chat, text, **kw: sent.append((chat, text))
    )
    return sent


@pytest.fixture
def items(buyer, plan, operator):
    """Ten orders of the shop, each waiting for its delivery."""
    return [queued(buyer, plan, operator)[1] for _ in range(10)]


@pytest.fixture
def colleague():
    return User.objects.create_user(phone="09120000131", is_staff=True)


def opened(items, user, *, every=timedelta(minutes=5), last=NOW, **changes) -> None:
    """Each item's details opened once, evenly spaced, the last of them at `last`."""
    CredentialAccessLog.objects.bulk_create(
        CredentialAccessLog(
            **{
                "order_item": item,
                "user": user,
                "ip": "198.51.100.7",
                "target": "delivery",
                "created_at": last - every * (len(items) - 1 - at),
                **changes,
            }
        )
        for at, item in enumerate(items)
    )


def report(at=NOW + timedelta(seconds=30)) -> None:
    with time_machine.travel(at, tick=False):
        report_many_openings.call_local()


def test_the_tenth_order_within_an_hour_is_told_once_through_both_channels(
    told, items, colleague, operator
):
    deliver(items[0], operator, note=NOTE)
    opened(items[:9], colleague, last=NOW - timedelta(minutes=5))
    report()
    assert not told and not mail.outbox

    opened(items[9:], colleague, ip="2001:db8::9")
    report()
    [(chat, message)] = told
    [letter] = mail.outbox
    assert chat == -100987 and letter.to == ["ops@example.test"]
    html = letter.alternatives[0].content
    # The first was opened 45 minutes before the last, at 13:45 in Tehran.
    for fact in ("۰۹۱۲۰۰۰۰۱۳۱", "۱۰ سفارش", "۴ دی ۱۴۰۵، ساعت ۱۳:۴۵", "198.51.100.7", "2001:db8::9"):
        assert fact in re.sub("<[^>]+>", "", message), fact
        assert fact in letter.body, fact
        assert fact in re.sub("<[^>]+>", "", html), fact
    for text in (message, letter.subject, letter.body, html):
        assert "۱۰ سفارش" in text
        assert VALUE not in text and NOTE not in text

    # Said once, though the ten stay within the last hour for a while.
    report(NOW + timedelta(minutes=5))
    assert len(told) == len(mail.outbox) == 1


def test_the_same_orders_again_and_a_whole_day_of_work_are_not_many_in_a_row(
    told, items, colleague
):
    for minutes in range(0, 50, 5):
        opened(items[:3], colleague, last=NOW - timedelta(minutes=minutes))
    opened(items, colleague, every=timedelta(minutes=30), last=NOW - timedelta(hours=2))
    report()
    assert not told and not mail.outbox


def test_what_customers_wrote_has_a_higher_limit_of_its_own(told, items, colleague, monkeypatch):
    """The work itself opens the customer's Gmail and words, once for nearly every order, so a
    day's ordinary work must not read as a stolen account."""
    for target in ("customer_input", "claim_detail"):
        opened(items, colleague, target=target)
    opened(items[:9], colleague)
    report()
    assert not told and not mail.outbox

    limits = [(kind, targets, 10) for kind, targets, _ in access_alert._LIMITS]
    monkeypatch.setattr(access_alert, "_LIMITS", limits)
    report()
    assert len(told) == 1


def test_the_owners_own_account_is_watched_and_a_customers_own_reading_is_not(
    told, items, buyer, operator
):
    assert operator.is_superuser
    opened(items, buyer, source="customer")
    report()
    assert not told
    opened(items, operator, ip=None)
    report()
    [(_, message)] = told
    assert operator.get_username() in message
    # An address nobody recorded is left out, not printed as empty.
    assert "نشانی شبکه" not in message + mail.outbox[0].body


def test_each_account_is_told_of_at_most_once_an_hour(told, items, colleague, operator):
    opened(items, colleague)
    opened(items, operator)
    report()
    assert len(told) == 2, "one account's word does not keep back another's"

    going_on = NOW + timedelta(minutes=40)
    opened(items, colleague, every=timedelta(minutes=1), last=going_on)
    report(going_on)
    assert len(told) == 2
    later = NOW + timedelta(minutes=62)
    opened(items, colleague, every=timedelta(minutes=1), last=later)
    report(later)
    assert len(told) == 3


def test_the_same_openings_are_told_once_however_late_the_next_look(told, items, colleague):
    """Ten openings within a minute are still in the last hour when the word's hour is over."""
    opened(items, colleague, every=timedelta(seconds=1))
    report(NOW + timedelta(seconds=1))
    assert len(told) == 1
    cache.delete(f"many-openings-said:{colleague.pk}")
    report(NOW + timedelta(hours=1, seconds=2))
    assert len(told) == 1
    # One more order is not ten more.
    opened(items[:1], colleague, last=NOW + timedelta(hours=1, seconds=3))
    report(NOW + timedelta(hours=1, seconds=4))
    assert len(told) == 1
    again = NOW + timedelta(hours=1, seconds=30)
    opened(items, colleague, every=timedelta(seconds=1), last=again)
    report(again + timedelta(seconds=1))
    assert len(told) == 2


def test_ten_openings_over_the_whole_hour_are_seen_a_minute_later(told, items, colleague):
    """The background program looks once a minute, so ten openings that took the whole hour
    end up to a minute before it looks."""
    opened(items, colleague, every=timedelta(minutes=60) / 9)
    report(NOW + timedelta(seconds=59))
    assert len(told) == 1


def test_one_channel_failing_leaves_the_other_and_both_failing_is_tried_again(
    told, items, colleague, monkeypatch, settings, caplog
):
    def down(*args, **kwargs):
        raise OSError("198.51.100.7 refused 123456:TESTTOKEN")

    working = telegram.send_message
    monkeypatch.setattr(telegram, "send_message", down)
    settings.EMAIL_BACKEND = "apps.orders.tests.test_access_alert.NoBackend"
    opened(items, colleague)
    report()
    assert not told and not mail.outbox
    assert "OSError" in caplog.text and "TESTTOKEN" not in caplog.text

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    report(NOW + timedelta(minutes=2))
    assert not told and len(mail.outbox) == 1
    monkeypatch.setattr(telegram, "send_message", working)
    report(NOW + timedelta(minutes=3))
    assert not told and len(mail.outbox) == 1, "one of the two arrived, so it is said"


def test_blank_channels_are_named_in_the_log_once(told, items, colleague, settings, caplog):
    settings.TELEGRAM_BOT_TOKEN = ""
    settings.OPERATOR_TELEGRAM_CHAT_ID = None
    settings.OPERATOR_ALERT_EMAIL = ""
    opened(items, colleague)
    report()
    report(NOW + timedelta(minutes=1))
    assert not told and not mail.outbox
    said = [
        row.getMessage() for row in caplog.records if "OPERATOR_ALERT_EMAIL" in row.getMessage()
    ]
    assert len(said) == 1 and "OPERATOR_TELEGRAM_CHAT_ID" in said[0]
    assert colleague.phone not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_opening_details_asks_nothing_of_the_background_program(told, buyer, plan, operator):
    """The opening is only written down: with the queue stopped it goes as it always does."""
    _order, item = queued(buyer, plan, operator)
    deliver(item, operator, note=NOTE)
    HUEY.storage.flush_all()
    for _ in range(3):
        content = services.reveal_delivery(
            order_id=item.order_id, item_id=item.pk, actor=operator, ip="198.51.100.7"
        )
        assert content.lines[0].value == VALUE
    assert not HUEY.pending() and not told


@pytest.mark.django_db(transaction=True)
def test_two_runs_at_once_send_one_alert(told, items, colleague):
    opened(items, colleague)
    together = Barrier(2)

    def run():
        try:
            together.wait(timeout=5)
            report_many_openings.call_local()
        finally:
            connection.close()

    with time_machine.travel(NOW, tick=False), ThreadPoolExecutor(2) as pool:
        for future in [pool.submit(run) for _ in range(2)]:
            future.result(timeout=20)
    assert len(told) == len(mail.outbox) == 1


def test_the_word_is_kept_for_an_hour_and_not_longer(told, items, colleague, monkeypatch):
    kept: list[int] = []
    add = cache.add
    monkeypatch.setattr(cache, "add", lambda *a, **kw: kept.append(kw["timeout"]) or add(*a, **kw))
    opened(items, colleague)
    report()
    assert kept == [3600]


class NoBackend:
    def __init__(self, **kwargs):
        pass

    def open(self):
        raise OSError("no relay")

    def close(self):
        pass
