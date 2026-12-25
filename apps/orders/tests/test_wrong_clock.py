"""A server that starts with its host's local time is hours ahead until a time server answers.
What was written in that time must not hold the shop up once the clock is right."""

import time
from datetime import timedelta

import pytest
import time_machine
from django.contrib.sessions.backends.db import SessionStore
from django.test import RequestFactory
from django.utils import timezone

from apps.accounts import services as accounts
from apps.catalog import supplier_feed
from apps.catalog.tests.test_supplier_worker import _configure_primary
from apps.orders import holiday, proof
from apps.orders.models import Holiday
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.payments.tests.test_refund_execution import execute

pytestmark = pytest.mark.django_db
AHEAD = timedelta(hours=3, minutes=30)


@pytest.fixture
def clock():
    with time_machine.travel(timezone.now(), tick=False) as moved:
        moved.shift(AHEAD)
        yield moved


def test_a_holiday_can_be_ended(clock, buyer, plan, operator):
    paid_order(buyer, operator, [OrderLine(plan, 1)])
    opened = holiday.start(actor=operator, expected_latest=None)
    clock.shift(-AHEAD)
    holiday.end(actor=operator, expected_open=opened.pk)
    assert not Holiday.objects.filter(ended_at=None).exists()


def test_a_debt_can_be_paid(clock, buyer, plan, operator):
    order, [item] = paid_order(buyer, operator, [OrderLine(plan, 1)])
    cancel(item, operator)
    clock.shift(-AHEAD)
    [paid] = execute(order, [item.refund], operator)
    assert paid.status == "executed"


def test_a_supplier_is_asked_again(clock, settings):
    _configure_primary(settings)
    job = supplier_feed.enqueue_supplier_refresh("primary")
    supplier_feed.SupplierSnapshot.objects.update(refresh_token="")
    clock.shift(-AHEAD)
    assert supplier_feed.enqueue_supplier_refresh("primary").pk != job.pk


def test_a_code_for_the_delivery_does_not_last_for_hours(clock, buyer, plan, monkeypatch):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    end = int(time.time()) + proof.TTL
    monkeypatch.setattr(proof.cache, "get", lambda *args: end)
    assert proof.is_confirmed(order=order, session_key="s")
    clock.shift(-AHEAD)
    assert not proof.is_confirmed(order=order, session_key="s")


def test_a_sign_in_is_not_fresh_for_hours(clock):
    request = RequestFactory().get("/")
    request.session = SessionStore()
    accounts.stamp_sign_in(None, request)
    clock.shift(timedelta(minutes=1))
    assert accounts.signed_in_lately(request)
    clock.shift(-AHEAD)
    assert not accounts.signed_in_lately(request)
