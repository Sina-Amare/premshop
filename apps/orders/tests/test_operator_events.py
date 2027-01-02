"""Tests for the durable OperatorEvent outbox, cards, nightly report, bidi, and security alerts."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
import time_machine
from django.db import ProgrammingError, connection
from django.utils import timezone
from huey.contrib.djhuey import HUEY

from apps.accounts.models import PanelSignInEvent
from apps.accounts.services import deliver_panel_sign_in_alert
from apps.catalog import supplier_watch
from apps.catalog.models import (
    PlanSupplierLink,
    SupplierAlert,
    SupplierItem,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.core import email_log, quota_notices, sms_log, telegram
from apps.core.formatting import format_jalali
from apps.core.models import MailAttempt, MailCycleReading, SmsAttempt, SmsCreditReading
from apps.core.operator_alert import FSI, LRI, PDI, code_html, isolate_ltr, isolate_name
from apps.orders import holiday, operator_events, services
from apps.orders import work as order_work
from apps.orders.access_alert import tell_of_many_openings
from apps.orders.admin import queue_overview
from apps.orders.clock import TEHRAN
from apps.orders.models import CredentialAccessLog, OperatorEvent, OrderItem, OrderItemEvent
from apps.orders.tasks import deliver_operator_events
from apps.orders.tests.test_customer_input import waiting
from apps.orders.tests.test_delivery import NOTE, deliver, queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.payments import services as payment_services
from apps.payments.models import Payment, Refund
from apps.payments.selectors import reconciliation

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("many_orders")]

# On a phone «· ۱ ماهه» reads as «۱۰ ماهه»: the middle dot looks like the Persian zero.
DOT_BEFORE_DIGIT = re.compile(r"·[\s\u2066-\u2069]*[۰-۹]")


@pytest.fixture
def tg_calls(settings: Any, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    settings.TELEGRAM_BOT_TOKEN = "123456:TESTTOKEN_abcdefghijklmnopqrstuvwxyz0123"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = -100555444
    settings.PANEL_URL = "https://panel.example.test"
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-01"
    HUEY.storage.flush_all()
    calls: list[dict[str, Any]] = []

    def fake_send(
        chat_id: int,
        text: str,
        *,
        buttons: Any = None,
        rich: bool = False,
        disable_notification: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        calls.append(
            {
                "chat_id": chat_id,
                "text": text,
                "buttons": buttons,
                "rich": rich,
                "silent": disable_notification,
            }
        )
        return {"message_id": len(calls)}

    monkeypatch.setattr(telegram, "send_message", fake_send)
    monkeypatch.setattr(telegram, "call", lambda method, payload, **kwargs: {"id": 1})
    return calls


def _drain_huey() -> None:
    while task := HUEY.dequeue():
        HUEY.execute(task)


def make_order(buyer: Any, plan: Any, *, quantity: int = 1) -> Any:
    return services.place_order(
        user=buyer,
        lines=[services.OrderLine(plan=plan, quantity=quantity)],
    )


def test_outbox_survives_single_failure_hour_outage_429_and_worker_crash(
    tg_calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    buyer: Any,
    plan: Any,
    operator: Any,
) -> None:
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    with time_machine.travel(t0, tick=False):
        order1 = make_order(buyer, plan, quantity=1)
    # Two pending events in the outbox.
    row1 = OperatorEvent.objects.get(kind=OperatorEvent.Kind.ORDER_PLACED, order=order1)
    # Create a second independent event for a second buyer so both are pending together.
    from apps.accounts.models import User

    buyer2 = User.objects.create_user("b2@example.test", phone="09120009992")
    with time_machine.travel(t0 + timedelta(seconds=5), tick=False):
        order2 = make_order(buyer2, plan, quantity=1)
    row2 = OperatorEvent.objects.get(kind=OperatorEvent.Kind.ORDER_PLACED, order=order2)
    HUEY.storage.flush_all()

    # 1) Single transient failure stops the run on the first card (row2 is not attempted).
    attempts_seen: list[int] = []

    def fail_network(*args: Any, **kwargs: Any) -> Any:
        attempts_seen.append(1)
        raise telegram.TelegramError(None, uncertain=False)

    monkeypatch.setattr(telegram, "send_message", fail_network)
    with time_machine.travel(t0 + timedelta(seconds=10), tick=False):
        assert operator_events.deliver_pending_events() == 0
    assert len(attempts_seen) == 1
    row1.refresh_from_db()
    row2.refresh_from_db()
    assert row1.status == OperatorEvent.Status.PENDING and row1.attempts == 1
    assert row1.next_attempt_at == t0 + timedelta(seconds=70)
    assert row2.attempts == 0

    # 2) Hourly outage: repeated failures over an hour keep the row alive until Telegram recovers.
    cur = t0 + timedelta(minutes=2)
    for step_minutes in (2, 10, 30, 65):
        cur = t0 + timedelta(minutes=step_minutes)
        with time_machine.travel(cur, tick=False):
            operator_events.deliver_pending_events()
    row1.refresh_from_db()
    assert row1.status == OperatorEvent.Status.PENDING
    assert row1.next_attempt_at is not None

    # 3) 429 with retry_after=900 honors retry_after and stops the run.
    def rate_limited(*args: Any, **kwargs: Any) -> Any:
        raise telegram.TelegramError(429, retry_after=900, uncertain=False)

    monkeypatch.setattr(telegram, "send_message", rate_limited)
    rate_at = row1.next_attempt_at + timedelta(seconds=1)
    with time_machine.travel(rate_at, tick=False):
        assert operator_events.deliver_pending_events() == 0
    row1.refresh_from_db()
    assert row1.status == OperatorEvent.Status.PENDING
    assert row1.next_attempt_at is not None
    assert row1.next_attempt_at >= rate_at + timedelta(seconds=900)

    # 4) Worker dies after claiming lease (before sending): expired lease is reclaimed & sent.
    dead_at = row1.next_attempt_at + timedelta(seconds=5)
    OperatorEvent.objects.filter(pk=row1.pk).update(
        status=OperatorEvent.Status.SENDING,
        attempt_token="deadworker",  # noqa: S106
        lease_until=dead_at - timedelta(seconds=1),
    )

    def succeed(*args: Any, **kwargs: Any) -> dict[str, Any]:
        tg_calls.append({"text": args[1], "silent": kwargs.get("disable_notification")})
        return {"message_id": len(tg_calls)}

    monkeypatch.setattr(telegram, "send_message", succeed)
    with time_machine.travel(dead_at, tick=False):
        sent = operator_events.deliver_pending_events()
    assert sent == 2
    row1.refresh_from_db()
    row2.refresh_from_db()
    assert row1.status == OperatorEvent.Status.SENT
    assert row2.status == OperatorEvent.Status.SENT


def test_redis_enqueue_failure_does_not_block_or_lose_customer_input_card(
    tg_calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    buyer: Any,
    plan: Any,
    operator: Any,
) -> None:
    order, item = waiting(buyer, plan, operator)
    _drain_huey()
    tg_calls.clear()

    def broken_redis() -> None:
        raise RuntimeError("redis down")

    monkeypatch.setattr("apps.orders.tasks.deliver_operator_events_now", broken_redis)
    services.submit_customer_input(
        order_id=order.pk,
        item_id=item.pk,
        actor=buyer,
        expected_event_id=item.events.latest("pk").pk,
        customer_input="buyer.inbox@gmail.com",
    )
    # Row committed atomically despite broken Redis; minute run delivers it cleanly.
    row = OperatorEvent.objects.get(kind=OperatorEvent.Kind.INPUT_RECEIVED, order_item=item)
    assert row.status == OperatorEvent.Status.PENDING
    assert operator_events.deliver_pending_events() == 1
    assert len(tg_calls) == 1
    assert "اطلاعات مشتری ثبت شد" in tg_calls[0]["text"]
    assert "buyer.inbox@gmail.com" not in tg_calls[0]["text"]


def test_order_placed_and_unpaid_cancelled_and_expired_cards(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    # 1. Placed order card (silent, with 5 grouped units -> once with count).
    plan.max_quantity = 10
    plan.save(update_fields=["max_quantity"])
    t0 = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
    with time_machine.travel(t0, tick=False):
        order = make_order(buyer, plan, quantity=5)
        _drain_huey()
    assert len(tg_calls) == 1
    placed = tg_calls[0]
    assert placed["silent"] is True
    assert "سفارش جدید ثبت شد" in placed["text"]
    assert "مهلت پرداخت" in placed["text"]
    assert "زمان ثبت" in placed["text"]
    assert f"{FSI}{plan.product.name}{PDI}، {FSI}{plan.title}{PDI} (۵ عدد)" in placed["text"]
    assert not DOT_BEFORE_DIGIT.search(placed["text"])
    assert "مورد دیگر" not in placed["text"]

    # 2. Unpaid order cancelled by operator (silent, names operator).
    tg_calls.clear()
    with time_machine.travel(t0 + timedelta(minutes=10), tick=False):
        services.cancel_unpaid_order(order_id=order.pk, actor=operator, note="تست")
        _drain_huey()
    assert len(tg_calls) == 1
    assert tg_calls[0]["silent"] is True
    assert "سفارش پرداخت‌نشده لغو شد" in tg_calls[0]["text"]
    assert "پشتیبانی پیش از پرداخت لغو کرد" in tg_calls[0]["text"]

    # 3. Unpaid order expired by system (silent, says deadline ended).
    tg_calls.clear()
    with time_machine.travel(t0 + timedelta(hours=1), tick=False):
        make_order(buyer, plan, quantity=1)
        _drain_huey()
    tg_calls.clear()
    with time_machine.travel(t0 + timedelta(hours=26), tick=False):
        assert services.expire_unpaid_orders() == 1
        _drain_huey()
    assert len(tg_calls) == 1
    assert tg_calls[0]["silent"] is True
    assert "سفارش پرداخت‌نشده لغو شد" in tg_calls[0]["text"]
    assert "پایان مهلت پرداخت" in tg_calls[0]["text"]


def test_refund_batch_sends_one_card_and_refund_returned_sends_one_loud_card(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    order = make_order(buyer, plan, quantity=3)
    payment = payment_services.record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="PAY-BATCH-1"
    )
    payment_services.confirm_payment(payment_id=payment.pk, actor=operator)
    _drain_huey()

    for it in order.items.order_by("pk"):
        services.cancel_paid_item(
            order_id=order.pk,
            item_id=it.pk,
            actor=operator,
            expected_event_id=it.events.latest("pk").pk,
            reason=OrderItem.CancelReason.SUPPLY_FAILURE,
            note="ناموجود",
        )
    _drain_huey()
    tg_calls.clear()

    refunds = list(Refund.objects.filter(order_item__order=order).order_by("pk"))
    assert len(refunds) == 3
    total = sum(r.amount for r in refunds)
    payment_services.execute_refunds(
        order_id=order.pk,
        refund_ids=[r.pk for r in refunds],
        actor=operator,
        amount=total,
        destination_kind=Refund.Destination.CARD,
        destination_last4="4321",
        bank_ref="REF-BATCH-3",
        executed_at=timezone.now(),
    )
    _drain_huey()
    assert len(tg_calls) == 1
    assert tg_calls[0]["silent"] is True
    assert "بازپرداخت واریز شد" in tg_calls[0]["text"]
    assert "۳ مورد" in tg_calls[0]["text"]
    assert "(۳ عدد)" in tg_calls[0]["text"]

    # Bank returns the transfer -> ONE loud card with total and count.
    tg_calls.clear()
    first_refund = refunds[0]
    payment_services.return_transfer(
        refund_id=first_refund.pk,
        actor=operator,
        returned_on=timezone.localdate(),
        expected_event_id=first_refund.order_item.events.latest("pk").pk,
    )
    _drain_huey()
    assert len(tg_calls) == 1
    assert tg_calls[0]["silent"] is False
    assert "واریز بازپرداخت برگشت خورد" in tg_calls[0]["text"]
    assert "۳ مورد" in tg_calls[0]["text"]
    assert tg_calls[0]["buttons"][0][0]["style"] == "danger"


def test_payment_undone_has_amount_without_free_text_and_stale_cards_respect_moved_on_state(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    t0 = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
    with time_machine.travel(t0, tick=False):
        order, item = queued(buyer, plan, operator)
        # Hold delivery before draining: now undo the payment with a customer phone in undo_reason.
        payment = Payment.objects.get(order=order, status=Payment.Status.VERIFIED)
        private_note = "مشتری علی رضایی ۰۹۱۲۹۹۹۸۸۷۷ اشتباه واریز کرد"
        payment_services.undo_payment(payment_id=payment.pk, actor=operator, reason=private_note)
        HUEY.storage.flush_all()
        operator_events.deliver_pending_events(now=t0 + timedelta(minutes=5))

    # The undone payment_confirmed card is skipped (never rings "new order paid"); payment_undone sends with amount and NO free text.
    texts = [c["text"] for c in tg_calls]
    assert not any("سفارش جدید پرداخت شد" in text for text in texts)
    undone_cards = [c for c in tg_calls if "ثبت پرداخت لغو شد" in c["text"]]
    assert len(undone_cards) == 1
    assert "مبلغ:" in undone_cards[0]["text"]
    assert "علت:" not in undone_cards[0]["text"]
    assert "علی رضایی" not in undone_cards[0]["text"]
    assert "۰۹۱۲۹۹۹۸۸۷۷" not in undone_cards[0]["text"]

    # Delayed first delivery + later replacement: first card keeps its own cost, answered claim is skipped.
    from apps.accounts.models import User

    buyer2 = User.objects.create_user("stale2@example.test", phone="09120009982")
    buyer3 = User.objects.create_user("stale3@example.test", phone="09120009983")
    tg_calls.clear()
    with time_machine.travel(t0 + timedelta(hours=1), tick=False):
        order2, item2 = queued(buyer2, plan, operator)
        _drain_huey()
        tg_calls.clear()

        deliver(item2, operator, note=NOTE, actual_cost=Decimal("100000"))
        # Hold delivery card in outbox while claim + replacement happen later with a loss!
        HUEY.storage.flush_all()
    with time_machine.travel(t0 + timedelta(hours=2), tick=False):
        services.open_customer_claim(
            order_id=order2.pk,
            item_id=item2.pk,
            actor=buyer2,
            expected_event_id=item2.events.latest("pk").pk,
            reason=OrderItemEvent.ClaimReason.DETAILS,
        )
        services.replace_delivery(
            order_id=order2.pk,
            item_id=item2.pk,
            actor=operator,
            expected_event_id=item2.events.latest("pk").pk,
            lines=(services.DeliveryLine("ایمیل", "rep@example.test"),),
            note="جایگزین",
            expires_at=timezone.localdate() + timedelta(days=30),
            extra_cost=Decimal("500000"),
        )
        HUEY.storage.flush_all()
        operator_events.deliver_pending_events(now=t0 + timedelta(hours=3))

    # Answered claim is skipped; first delivery keeps 100,000 cost; replacement shows loss as «ضرر».
    assert not any("درخواست تعویض جدید" in c["text"] for c in tg_calls)
    first_card = next(c for c in tg_calls if "تحویل ثبت شد" in c["text"])
    rep_card = next(c for c in tg_calls if "تعویض ثبت شد" in c["text"])
    assert "۱۰۰,۰۰۰ تومان" in first_card["text"]
    assert "۶۰۰,۰۰۰ تومان" not in first_card["text"]
    assert "ضرر کل این مورد:" in rep_card["text"]
    assert "سود کل این مورد: -" not in rep_card["text"]

    # Delayed customer_input_received after item is already delivered -> skipped.
    tg_calls.clear()
    order3, item3 = waiting(buyer3, plan, operator)
    _drain_huey()
    tg_calls.clear()
    services.submit_customer_input(
        order_id=order3.pk,
        item_id=item3.pk,
        actor=buyer3,
        expected_event_id=item3.events.latest("pk").pk,
        customer_input="late@example.test",
    )
    HUEY.storage.flush_all()
    deliver(item3, operator, note=NOTE, actual_cost=Decimal("100000"))
    HUEY.storage.flush_all()
    operator_events.deliver_pending_events()
    assert not any("اطلاعات مشتری ثبت شد" in c["text"] for c in tg_calls)


def test_customer_input_during_holiday_hides_passed_deadline(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    with time_machine.travel(t0, tick=False):
        order, item = waiting(buyer, plan, operator)
        _drain_huey()
        tg_calls.clear()
        holiday.start(actor=operator, expected_latest=None)
    # Move past the original due_at while the holiday is still open.
    with time_machine.travel(t0 + timedelta(days=3), tick=False):
        services.submit_customer_input(
            order_id=order.pk,
            item_id=item.pk,
            actor=buyer,
            expected_event_id=item.events.latest("pk").pk,
            customer_input="holiday@example.test",
        )
        _drain_huey()
    assert len(tg_calls) == 1
    assert "متوقف در تعطیلی" in tg_calls[0]["text"]


def test_nightly_report_runs_after_0005_tehran_and_matches_panel_across_all_edge_cases(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    from apps.accounts.models import User

    # Plan is renewable so we can also test expiring-soon wording.
    plan.product.renewable = True
    plan.product.save(update_fields=["renewable"])
    report_day = date(2026, 12, 26)
    prev_day = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    day_morning = datetime(2026, 12, 26, 7, 0, tzinfo=UTC)  # 10:30 Tehran
    day_evening = datetime(2026, 12, 26, 20, 15, tzinfo=UTC)  # 23:45 Tehran (after old 23:30!)

    buyers = [
        User.objects.create_user(f"rep{i}@example.test", phone=f"0912000880{i}") for i in range(9)
    ]

    # Prior day setup:
    # - b0: delivered yesterday (will get replacement with extra_cost today + staff claim today)
    # - b1: paid yesterday (will have payment undone today)
    # - b2: cancelled yesterday, refund transfer executed yesterday evening, entered this morning
    # - b3: delivered yesterday, buyer claim rejected today (must NOT count as replacement)
    with time_machine.travel(prev_day, tick=False):
        o0, i0 = queued(buyers[0], plan, operator)
        deliver(i0, operator, note=NOTE, actual_cost=Decimal("100000"))

        o1, _i1 = queued(buyers[1], plan, operator)
        p1 = Payment.objects.get(order=o1, status=Payment.Status.VERIFIED)

        o2, i2 = queued(buyers[2], plan, operator)
        services.cancel_paid_item(
            order_id=o2.pk,
            item_id=i2.pk,
            actor=operator,
            expected_event_id=i2.events.latest("pk").pk,
            reason=OrderItem.CancelReason.SUPPLY_FAILURE,
            note="ناموجود",
        )
        r2 = Refund.objects.get(order_item=i2)

        o3, i3 = queued(buyers[3], plan, operator)
        deliver(i3, operator, note=NOTE, actual_cost=Decimal("100000"))
        services.open_customer_claim(
            order_id=o3.pk,
            item_id=i3.pk,
            actor=buyers[3],
            expected_event_id=i3.events.latest("pk").pk,
            reason=OrderItemEvent.ClaimReason.DETAILS,
        )

    # Report day (2026-12-26):
    with time_machine.travel(day_morning, tick=False):
        # 1) Staff opens claim on i0 and replaces it with 60,000 extra cost.
        services.open_claim(
            order_id=o0.pk,
            item_id=i0.pk,
            actor=operator,
            expected_event_id=i0.events.latest("pk").pk,
            note="تأیید مشکل",
            reason=OrderItemEvent.ClaimReason.DETAILS,
        )
        services.replace_delivery(
            order_id=o0.pk,
            item_id=i0.pk,
            actor=operator,
            expected_event_id=i0.events.latest("pk").pk,
            lines=(services.DeliveryLine("ایمیل", "r0@example.test"),),
            note="جایگزین",
            expires_at=report_day + timedelta(days=5),
            extra_cost=Decimal("60000"),
        )

        # 2) Undo yesterday's payment p1 today.
        payment_services.undo_payment(payment_id=p1.pk, actor=operator, reason="اشتباه")

        # 3) Enter backdated refund r2 this morning for yesterday's transfer time.
        payment_services.execute_refunds(
            order_id=o2.pk,
            refund_ids=[r2.pk],
            actor=operator,
            amount=r2.amount,
            destination_kind=Refund.Destination.CARD,
            destination_last4="1111",
            bank_ref="BACKDATED-1",
            executed_at=prev_day + timedelta(hours=2),
        )

        # 4) Reject claim on i3 today (must NOT count as replacement!).
        services.reject_claim(
            order_id=o3.pk,
            item_id=i3.pk,
            actor=operator,
            expected_event_id=i3.events.latest("pk").pk,
            answer="اکانت سالم است",
        )

        # 5) b4: paid, delivered, buyer opens claim, then cancelled & refunded AND returned on the SAME day!
        # Must NOT count in profit, MUST appear in sent & returned, return must NOT add a cancellation.
        o4, i4 = queued(buyers[4], plan, operator)
        deliver(i4, operator, note=NOTE, actual_cost=Decimal("50000"))
        services.open_customer_claim(
            order_id=o4.pk,
            item_id=i4.pk,
            actor=buyers[4],
            expected_event_id=i4.events.latest("pk").pk,
            reason=OrderItemEvent.ClaimReason.DETAILS,
        )
        services.cancel_paid_item(
            order_id=o4.pk,
            item_id=i4.pk,
            actor=operator,
            expected_event_id=i4.events.latest("pk").pk,
            reason=OrderItem.CancelReason.WARRANTY_REFUND,
            note="لغو",
        )
        r4 = Refund.objects.get(order_item=i4)
        payment_services.execute_refunds(
            order_id=o4.pk,
            refund_ids=[r4.pk],
            actor=operator,
            amount=r4.amount,
            destination_kind=Refund.Destination.CARD,
            destination_last4="2222",
            bank_ref="SAMEDAY-RET",
            executed_at=day_morning,
        )
        payment_services.return_transfer(
            refund_id=r4.pk,
            actor=operator,
            returned_on=report_day,
            expected_event_id=i4.events.latest("pk").pk,
        )

        # 6) b5: open unpaid order + unmatched money in bank.
        make_order(buyers[5], plan, quantity=1)
        payment_services.list_unmatched_money(
            actor=operator,
            amount=Decimal("250000"),
            bank_ref="UNMATCH-99",
            arrived_on=report_day,
        )

    # 7) b6: paid & delivered at 23:45 Tehran (after old 23:30 cutoff!), standing profit = price - 100k.
    with time_machine.travel(day_evening, tick=False):
        o6, i6 = queued(buyers[6], plan, operator)
        deliver(i6, operator, note=NOTE, actual_cost=Decimal("100000"))
        _drain_huey()

    # Failed mail reading + unread urgent supplier alert.
    supplier = SupplierSnapshot.objects.create(key="sup_rep", display_name="RepSup")
    SupplierAlert.objects.create(
        dedupe_key="rep-alert-1",
        kind=SupplierAlert.Kind.ALL_SUPPLY_OOS,
        severity=SupplierAlert.Severity.URGENT,
        supplier=supplier,
        title="توقف فروش",
        body_html="<b>توقف</b>",
    )
    MailCycleReading.objects.create(
        started_at=day_evening,
        read_at=day_evening,
        outcome=MailCycleReading.Outcome.FAILED,
    )
    SmsCreditReading.objects.create(
        started_at=day_evening,
        read_at=day_evening,
        credit=Decimal("700"),
        outcome=SmsCreditReading.Outcome.READ,
    )

    tg_calls.clear()

    # Before 00:05 Tehran (20:34 UTC), minute run does NOT queue yesterday's report yet.
    with time_machine.travel(datetime(2026, 12, 26, 20, 34, tzinfo=UTC), tick=False):
        assert operator_events.ensure_daily_report() is None

    # At 00:05 Tehran (20:35 UTC on Dec 26 = 00:05 Tehran Dec 27), missed 00:05 run is caught up
    # by the minute task `deliver_operator_events`, covering Dec 26!
    run_at = datetime(2026, 12, 26, 20, 40, tzinfo=UTC)
    with time_machine.travel(run_at, tick=False):
        assert deliver_operator_events.call_local() == 1
        # Subsequent call is a no-op because the OperatorEvent row is already SENT.
        assert deliver_operator_events.call_local() == 0

    assert len(tg_calls) == 1
    msg = tg_calls[0]["text"]
    assert tg_calls[0]["silent"] is True

    # Compare directly against the panel's own reconciliation & queue selectors!
    recon = reconciliation(report_day, viewable=lambda ids: set(ids))
    assert len(recon["payments"]) == 2  # o4 and o6 (including 23:45 Tehran!)
    assert f"سفارش پرداخت‌شده: ۲ مورد، {operator_events._toman(recon['payment_total'])}" in msg
    assert not DOT_BEFORE_DIGIT.search(msg)
    assert "پرداخت لغوشده: ۱" in msg
    assert "تحویل‌شده: ۲ مورد، تعویض: ۱ مورد" in msg  # rejected claim NOT counted as replacement!
    assert "هزینه‌ی تعویض‌ها: ۶۰,۰۰۰ تومان" in msg
    # i6 kept its price; i4's price went back to the buyer and only its cost stayed with the shop.
    expected_net = (
        (plan.sale_price - Decimal("100000"))
        + (plan.sale_price - Decimal("50000") - r4.amount)
        - Decimal("60000")
    )
    assert f"بازپرداخت محصول‌های تحویل‌شده: {operator_events._toman(r4.amount)}" in msg
    if expected_net < 0:
        assert f"ضرر برآوردی روز: {operator_events._toman(-expected_net)}" in msg
    else:
        assert f"سود برآوردی روز: {operator_events._toman(expected_net)}" in msg
    assert (
        "درخواست تعویض ثبت‌شده: ۲ مورد" in msg
    )  # staff claim on i0 + buyer claim on i4 both counted!
    assert "لغو پس از پرداخت: ۱ مورد" in msg  # returned refund on i4 is NOT a second cancellation!
    assert "بازپرداخت واریزشده: ۱ مورد" in msg  # same-day executed & returned r4 IS in sent!
    assert "بازپرداخت برگشت‌خورده: ۱ مورد" in msg  # same-day returned r4 IS in returned!
    assert "بازپرداخت ثبت‌شده برای روزهای قبل: ۱ مورد" in msg  # backdated r2 entered this morning!

    # Panel queue parity (counted by orders, includes unpaid + unmatched!).
    tiles = queue_overview(operator)
    jobs = order_work.order_jobs(tiles)
    unmatched = order_work.unmatched_job()
    assert any(j.key == "unpaid" for j in jobs)
    assert unmatched is not None
    assert "همه‌ی صف‌ها خالی است." not in msg
    assert "سفارش در انتظار پرداخت" in msg
    assert "پول بلاتکلیف در حساب" in msg
    assert "اشتراک‌های رو به پایان در ۷ روز آینده: ۱ مورد" in msg
    assert "تمدیدهای ۷ روز آینده" not in msg
    assert "هشدار تأمین‌کننده بررسی‌نشده: ۱ (۱ فوری)" in msg
    # The panel's own words about mail and SMS, with the credit it shows.
    for quota, lines in (
        (quota_notices.mail_quota(), quota_notices.mail_lines),
        (quota_notices.sms_quota(), quota_notices.sms_lines),
    ):
        for line in lines(quota):
            assert line.text in msg
    assert "ایمیل" in msg.split("سلامت سرویس")[1]


def test_bidi_helpers_supplier_price_line_and_code_html(
    plan: Any,
) -> None:
    # D.13: FSI for names keeps Persian names RTL; LRI reserved for strictly LTR tokens.
    mixed = "اشتراک ChatGPT پلاس"
    assert isolate_name(mixed) == f"{FSI}{mixed}{PDI}"
    assert LRI not in isolate_name(mixed)

    # D.15: code_html puts invisible bidi isolates OUTSIDE <code>.
    rendered = code_html("198.51.100.2")
    assert rendered == f"{LRI}<code>198.51.100.2</code>{PDI}"
    inside_code = re.search(r"<code>(.*?)</code>", rendered)
    assert inside_code is not None and inside_code.group(1) == "198.51.100.2"
    assert LRI not in inside_code.group(1) and PDI not in inside_code.group(1)

    # D.14: Supplier price line isolates each non-USD amount individually, and headline isolates only product name.
    from apps.catalog import supplier_feed

    plan.product.name = "ChatGPT Plus"
    plan.product.save(update_fields=["name"])
    now = timezone.now()
    SupplierSettings.objects.update_or_create(pk=1, defaults={"usdt_rate_toman": 80000})
    supplier = SupplierSnapshot.objects.create(
        key="sup_usdt", display_name="تأمین‌کننده Alpha", fetched_at=now
    )
    s_item = SupplierItem.objects.create(
        supplier=supplier,
        product_id="sku-1",
        name="ChatGPT Plus 1m",
        price_amount=Decimal("6"),
        price_currency="USDT",
        stock_status="in_stock",
        is_active=True,
    )
    link = PlanSupplierLink.objects.create(
        plan=plan,
        supplier_item=s_item,
        priority=1,
        verified_at=now,
        price_baseline_amount=Decimal("5"),
        price_baseline_currency="USDT",
        price_baseline_at=now - timedelta(hours=2),
    )
    links = list(supplier_watch.plan_links([plan.pk], now=now))
    supply = supplier_watch.evaluate_plan_supply(plan, links, usdt_rate_toman=80000, now=now)
    assert supplier_watch._tell_of_price(supply, Decimal("20.0"), refresh_job=None, now=now)
    alert = SupplierAlert.objects.get(link=link)
    link.refresh_from_db()
    s_item.refresh_from_db()
    old_disp = supplier_feed.format_currency_amount(str(link.price_baseline_amount), "USDT")
    new_disp = supplier_feed.format_currency_amount(str(s_item.price_amount), "USDT")
    # Amounts isolated individually around ← (not wrapped as one LRI block).
    assert f"قیمت تأمین‌کننده: {isolate_ltr(old_disp)} ← {isolate_ltr(new_disp)}" in alert.body_html
    assert f"{LRI}{old_disp} ← {new_disp}{PDI}" not in alert.body_html
    # Each name keeps its own direction, so a Latin plan title is not turned round either.
    assert f"{FSI}{plan.product.name}{PDI}، {FSI}{plan.title}{PDI}" in alert.body_html
    assert not DOT_BEFORE_DIGIT.search(alert.body_html)
    assert f"{LRI}{plan.product.name} · {plan.title}{PDI}" not in alert.body_html


def test_signin_alerts_are_always_loud_without_panel_button_and_keep_exact_instructions(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    now = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    cases = [
        (
            PanelSignInEvent.Outcome.SIGNED_IN,
            False,
            "اگر این ورود کار خودتان یا همکارتان نیست، از روی سرور رمز عبور و کلید احراز هویت این حساب را عوض کنید.",
        ),
        (
            PanelSignInEvent.Outcome.SIGNED_IN,
            True,
            "اگر این ورود کار خودتان یا همکارتان نیست، از روی سرور رمز عبور و کلید احراز هویت این حساب را عوض کنید.",
        ),
        (
            PanelSignInEvent.Outcome.WRONG_CODE,
            False,
            "این یعنی رمز عبور این حساب ممکن است لو رفته باشد. همین حالا رمز عبور آن را عوض کنید.",
        ),
        (
            PanelSignInEvent.Outcome.NO_KEY,
            False,
            "اگر این کار خودتان نبوده، رمز عبور این حساب ممکن است لو رفته باشد. همین حالا رمز عبور آن را عوض کنید.",
        ),
        (
            "key_unreadable",
            False,
            "اگر این کار خودتان نبوده، رمز عبور این حساب ممکن است لو رفته باشد. رمز عبور را عوض کنید و کلید احراز هویت را از روی سرور دوباره بسازید.",
        ),
    ]
    for idx, (outcome, backup, _expected_footer) in enumerate(cases, start=1):
        deliver_panel_sign_in_alert(
            event_id=idx,
            account_label="09120000001",
            ip="198.51.100.2",
            outcome=outcome,
            used_backup_code=backup,
            happened_at=now,
        )
    assert len(tg_calls) == len(cases)
    for call, (_, _, expected_footer) in zip(tg_calls, cases, strict=True):
        assert call["silent"] is False
        assert call["buttons"] is None
        assert expected_footer in call["text"]
        assert f"{LRI}<code>198.51.100.2</code>{PDI}" in call["text"]

    # Many-openings alert carries exact closing instruction from templates/email/many_openings.txt.
    tg_calls.clear()
    items = [queued(buyer, plan, operator)[1] for _ in range(10)]
    _drain_huey()
    tg_calls.clear()
    CredentialAccessLog.objects.bulk_create(
        CredentialAccessLog(
            order_item=it,
            user=operator,
            ip="198.51.100.7",
            target="delivery",
            created_at=now - timedelta(minutes=i),
        )
        for i, it in enumerate(items)
    )
    with time_machine.travel(now + timedelta(seconds=20), tick=False):
        tell_of_many_openings()
    assert len(tg_calls) == 1
    assert (
        "اگر این کار خودتان یا همکارتان نیست، همین حالا از روی سرور رمز عبور و کلید احراز هویت این حساب را عوض کنید. "
        "با عوض شدن کلید، این حساب از همه‌ی دستگاه‌ها خارج می‌شود."
    ) in tg_calls[0]["text"]


def _texts(calls: list[dict[str, Any]]) -> list[str]:
    return [call["text"] for call in calls]


@pytest.mark.parametrize(
    "error",
    [
        telegram.TelegramError(502, uncertain=True),
        telegram.TelegramError(None, uncertain=True),
        telegram.TelegramError(None),
        telegram.TelegramError(403),
        telegram.TelegramError(400),
    ],
    ids=["bad_gateway", "no_answer", "refused", "bot_taken_out", "bad_request"],
)
def test_a_two_hour_failure_loses_no_card_and_they_come_soon_after(
    tg_calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    buyer: Any,
    plan: Any,
    operator: Any,
    error: telegram.TelegramError,
) -> None:
    working = telegram.send_message
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(telegram, "send_message", fail)
    if error.status not in (400, 403):  # those answer about the chat, not for Telegram
        monkeypatch.setattr(telegram, "call", fail)
    with time_machine.travel(t0, tick=False):
        queued(buyer, plan, operator)
        HUEY.storage.flush_all()
    for minute in range(120):
        operator_events.deliver_pending_events(now=t0 + timedelta(minutes=minute))
    assert not tg_calls

    monkeypatch.setattr(telegram, "send_message", working)
    monkeypatch.setattr(telegram, "call", lambda *args, **kwargs: {"id": 1})
    for minute in range(120, 136):
        operator_events.deliver_pending_events(now=t0 + timedelta(minutes=minute))
    assert sum("سفارش جدید پرداخت شد" in text for text in _texts(tg_calls)) == 1


def test_a_card_that_may_have_come_is_repeated_ten_times_at_most_and_giving_up_is_logged(
    tg_calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    buyer: Any,
    plan: Any,
    operator: Any,
) -> None:
    sends: list[int] = []

    def no_answer(*args: Any, **kwargs: Any) -> Any:
        sends.append(1)
        raise telegram.TelegramError(None, uncertain=True)

    monkeypatch.setattr(telegram, "send_message", no_answer)
    queued(buyer, plan, operator)
    HUEY.storage.flush_all()
    now = timezone.now()
    for quarter in range(4 * 24):
        operator_events.deliver_pending_events(now=now + timedelta(minutes=15 * quarter))
    # A day of answers to `getMe` alone loses nothing yet.
    assert OperatorEvent.objects.get(kind="payment_confirmed").status == "pending"
    for quarter in range(4 * 24, 4 * 48):
        operator_events.deliver_pending_events(now=now + timedelta(minutes=15 * quarter))
    assert len(sends) == 10
    assert OperatorEvent.objects.get(kind="payment_confirmed").status == "failed"
    assert "given up" in caplog.text


def test_one_card_that_cannot_be_built_holds_back_no_other(
    tg_calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    buyer: Any,
    plan: Any,
    operator: Any,
) -> None:
    def broken(**kwargs: Any) -> Any:
        raise ValueError("a number the report did not expect")

    now = timezone.now()
    with monkeypatch.context() as patched:
        patched.setattr(operator_events, "build_daily_report", broken)
        operator_events.ensure_daily_report(date(2026, 12, 25), now=now)
        queued(buyer, plan, operator)
        HUEY.storage.flush_all()
        operator_events.deliver_pending_events(now=now + timedelta(seconds=5))
    assert any("سفارش جدید پرداخت شد" in text for text in _texts(tg_calls))

    # The report itself is not lost: it goes once the fault is mended.
    operator_events.deliver_pending_events(now=now + timedelta(minutes=2))
    assert any("گزارش روزانه" in text for text in _texts(tg_calls))


def test_a_long_run_gives_each_card_a_lease_of_its_own(
    tg_calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    buyer: Any,
    plan: Any,
    operator: Any,
) -> None:
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    with time_machine.travel(t0, tick=False) as clock:
        for day in (23, 24, 25):
            operator_events.ensure_daily_report(date(2026, 12, day))
        left: list[float] = []

        def slow(*args: Any, **kwargs: Any) -> Any:
            row = OperatorEvent.objects.get(status="sending")
            assert row.lease_until is not None
            left.append((row.lease_until - timezone.now()).total_seconds())
            clock.shift(20)
            return {"message_id": 1}

        monkeypatch.setattr(telegram, "send_message", slow)
        assert operator_events.deliver_pending_events() == 3
    assert left == [30, 30, 30]


@pytest.mark.parametrize("broken", ["row", "thread"])
def test_a_fault_of_the_card_never_reaches_the_customer(
    tg_calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    buyer: Any,
    plan: Any,
    operator: Any,
    broken: str,
) -> None:
    order, item = waiting(buyer, plan, operator)
    if broken == "row":

        def refuse(**kwargs: Any) -> Any:
            raise ProgrammingError("permission denied for table orders_operatorevent")

        monkeypatch.setattr(OperatorEvent.objects, "get_or_create", refuse)
    else:

        def no_thread(self: Any) -> None:
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(operator_events, "MemoryStorage", type("Other", (), {}))
        monkeypatch.setattr(operator_events.threading.Thread, "start", no_thread)
    services.submit_customer_input(
        order_id=order.pk,
        item_id=item.pk,
        actor=buyer,
        expected_event_id=item.events.latest("pk").pk,
        customer_input="buyer@example.test",
    )
    item.refresh_from_db()
    assert item.status == OrderItem.Status.QUEUED
    assert operator_events._enqueue_lock.acquire(blocking=False)
    operator_events._enqueue_lock.release()


def _report(day: date) -> str:
    at = datetime.combine(day + timedelta(days=1), time(0, 5), tzinfo=TEHRAN)
    return operator_events.build_daily_report(day=day, now=at)[0]


def test_the_days_profit_adds_up_to_what_the_shop_kept(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    """Two sold and delivered on the 25th, one refunded that day and the other on the 26th."""
    price, cost = plan.sale_price, Decimal("50000")

    def cancel(item: Any) -> None:
        services.open_customer_claim(
            order_id=item.order_id,
            item_id=item.pk,
            actor=buyer,
            expected_event_id=item.events.latest("pk").pk,
            reason=OrderItemEvent.ClaimReason.DETAILS,
        )
        services.cancel_paid_item(
            order_id=item.order_id,
            item_id=item.pk,
            actor=operator,
            expected_event_id=item.events.latest("pk").pk,
            reason=OrderItem.CancelReason.WARRANTY_REFUND,
            note="خراب بود",
        )

    with time_machine.travel(datetime(2026, 12, 25, 8, 0, tzinfo=UTC), tick=False):
        items = [queued(buyer, plan, operator)[1] for _ in range(2)]
        for item in items:
            deliver(item, operator, note=NOTE, actual_cost=cost)
        cancel(items[0])
    with time_machine.travel(datetime(2026, 12, 26, 8, 0, tzinfo=UTC), tick=False):
        cancel(items[1])

    first, second = (Refund.objects.get(order_item=item).amount for item in items)
    kept = 2 * (price - cost) - first
    word = "ضرر" if kept < 0 else "سود"
    assert f"{word} برآوردی روز: {operator_events._toman(abs(kept))}" in _report(date(2026, 12, 25))
    assert f"ضرر برآوردی روز: {operator_events._toman(second)}" in _report(date(2026, 12, 26))


def test_every_finished_day_gets_its_report_after_a_long_stop(
    tg_calls: list[dict[str, Any]],
) -> None:
    operator_events.ensure_daily_report(date(2026, 12, 20))
    operator_events.ensure_daily_report(now=datetime(2026, 12, 24, 9, 0, tzinfo=UTC))
    days = OperatorEvent.objects.order_by("report_day").values_list("report_day", flat=True)
    assert list(days) == [date(2026, 12, day) for day in (20, 21, 22, 23)]


def test_a_return_entered_a_day_later_is_in_that_days_report(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    sent_at = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)
    with time_machine.travel(sent_at, tick=False):
        order, item = queued(buyer, plan, operator)
        services.cancel_paid_item(
            order_id=order.pk,
            item_id=item.pk,
            actor=operator,
            expected_event_id=item.events.latest("pk").pk,
            reason=OrderItem.CancelReason.SUPPLY_FAILURE,
            note="ناموجود",
        )
        refund = Refund.objects.get(order_item=item)
        payment_services.execute_refunds(
            order_id=order.pk,
            refund_ids=[refund.pk],
            actor=operator,
            amount=refund.amount,
            destination_kind=Refund.Destination.CARD,
            destination_last4="1111",
            bank_ref="LATE-RETURN",
            executed_at=sent_at,
        )
    with time_machine.travel(sent_at + timedelta(days=2), tick=False):
        payment_services.return_transfer(
            refund_id=refund.pk,
            actor=operator,
            returned_on=date(2026, 12, 25),
            expected_event_id=item.events.latest("pk").pk,
        )
        _drain_huey()
    line = f"برگشت ثبت‌شده برای روزهای قبل: ۱ مورد، {operator_events._toman(refund.amount)}"
    assert line in _report(date(2026, 12, 26))
    assert "روزهای قبل" not in _report(date(2026, 12, 25))
    # The card tells the bank's day apart from the day it was entered.
    card = _texts(tg_calls)[-1]
    assert f"روز برگشت پول: {format_jalali(date(2026, 12, 25))}" in card
    assert f"زمان ثبت: {format_jalali(date(2026, 12, 26))}" in card


def test_an_order_paid_late_gets_no_card_saying_it_ended(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    t0 = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)
    with time_machine.travel(t0, tick=False):
        order = make_order(buyer, plan)
    with time_machine.travel(t0 + timedelta(hours=26), tick=False):
        assert services.expire_unpaid_orders() == 1
        HUEY.storage.flush_all()
        payment_services.record_manual_payment(
            order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="LATE-PAID"
        )
        for payment in Payment.objects.filter(order=order).exclude(status="verified"):
            payment_services.confirm_payment(payment_id=payment.pk, actor=operator)
        _drain_huey()
    texts = _texts(tg_calls)
    assert any("سفارش جدید پرداخت شد" in text for text in texts)
    assert not any("پایان مهلت پرداخت" in text for text in texts)

    # Not even once the shop has cancelled all of it after the payment.
    OperatorEvent.objects.filter(kind="unpaid_cancelled").update(
        status="pending", next_attempt_at=t0, last_error=""
    )
    item = order.items.get()
    services.cancel_paid_item(
        order_id=order.pk,
        item_id=item.pk,
        actor=operator,
        expected_event_id=item.events.latest("pk").pk,
        reason=OrderItem.CancelReason.SUPPLY_FAILURE,
        note="ناموجود",
    )
    HUEY.storage.flush_all()
    operator_events.deliver_pending_events()
    assert not any("پایان مهلت پرداخت" in text for text in _texts(tg_calls))


def test_the_report_says_when_mail_and_sms_do_not_go_out(
    tg_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    day = date(2026, 12, 25)
    noon = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
    assert "ناموفق" not in _report(day)
    MailAttempt.objects.create(
        template="payment_confirmed", recipient_hash="a", created_at=noon, status="rejected"
    )
    for hours in (0, 1, 24):
        SmsAttempt.objects.create(
            kind="login_code", created_at=noon + timedelta(hours=hours), status="rejected"
        )
    assert "ارسال ناموفق ایمیل در این روز: ۱" in _report(day)
    assert "ارسال ناموفق پیامک در این روز: ۲" in _report(day)
    assert "مثل همیشه" not in _report(day)  # the counts cannot promise that

    monkeypatch.setattr(email_log, "DAILY_LIMIT", 0)
    assert "فعلاً هیچ ایمیلی نمی‌فرستیم" in _report(day)


def test_a_failed_count_of_sms_does_not_stop_the_report(
    tg_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> Any:
        with connection.cursor() as cursor:
            cursor.execute("SELECT nothing_here")

    monkeypatch.setattr(sms_log, "usage", broken)
    operator_events.ensure_daily_report(date(2026, 12, 25))
    assert operator_events.deliver_pending_events() == 1
    assert "وضعیت ارسال پیامک در دسترس نیست" in tg_calls[0]["text"]


def test_a_refusal_of_the_whole_channel_ends_the_run(
    tg_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    tries: list[int] = []

    def no_chat(*args: Any, **kwargs: Any) -> Any:
        tries.append(1)
        raise telegram.TelegramError(400)

    monkeypatch.setattr(telegram, "send_message", no_chat)
    for day in range(10, 20):
        operator_events.ensure_daily_report(date(2026, 12, day))
    operator_events.deliver_pending_events()
    assert len(tries) == 3


def test_a_late_refund_card_says_when_the_money_is_owed_again(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    order, item = queued(buyer, plan, operator)
    services.cancel_paid_item(
        order_id=order.pk,
        item_id=item.pk,
        actor=operator,
        expected_event_id=item.events.latest("pk").pk,
        reason=OrderItem.CancelReason.SUPPLY_FAILURE,
        note="ناموجود",
    )
    refund = Refund.objects.get(order_item=item)
    payment_services.execute_refunds(
        order_id=order.pk,
        refund_ids=[refund.pk],
        actor=operator,
        amount=refund.amount,
        destination_kind=Refund.Destination.CARD,
        destination_last4="1111",
        bank_ref="SENT-THEN-BACK",
        executed_at=timezone.now(),
    )
    payment_services.return_transfer(
        refund_id=refund.pk,
        actor=operator,
        returned_on=timezone.localdate(),
        expected_event_id=item.events.latest("pk").pk,
    )
    HUEY.storage.flush_all()
    operator_events.deliver_pending_events()
    sent = next(text for text in _texts(tg_calls) if "بازپرداخت واریز شد" in text)
    assert f"{operator_events._toman(refund.amount)} دوباره بدهی است" in sent


def test_migration_0037_operator_event_is_reversible() -> None:
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    try:
        executor.migrate([("orders", "0036_access_log_names")])
        with connection.cursor() as cur:
            assert "orders_operatorevent" not in connection.introspection.table_names(cur)
        executor = MigrationExecutor(connection)
        executor.migrate([("orders", "0037_operator_event")])
        with connection.cursor() as cur:
            assert "orders_operatorevent" in connection.introspection.table_names(cur)
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
