"""Tests for the operator Telegram events feed and end-of-night daily report."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import time_machine
from django.utils import timezone
from huey.contrib.djhuey import HUEY

from apps.accounts.models import PanelSignInEvent
from apps.accounts.services import deliver_panel_sign_in_alert
from apps.catalog.models import SupplierAlert, SupplierSnapshot
from apps.core import telegram
from apps.core.models import MailCycleReading, SmsCreditReading
from apps.core.operator_alert import LRI, PDI
from apps.orders import operator_events, services
from apps.orders.models import OrderItem, OrderItemEvent
from apps.orders.tasks import send_daily_events_report
from apps.orders.tests.test_customer_input import waiting
from apps.orders.tests.test_delivery import NOTE, VALUE, deliver, queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.payments import services as payment_services
from apps.payments.models import Refund

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("many_orders")]


@pytest.fixture
def tg_calls(settings: Any, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    settings.TELEGRAM_BOT_TOKEN = "123456:TESTTOKEN_abcdefghijklmnopqrstuvwxyz0123"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = -100555444
    settings.PANEL_URL = "https://panel.example.test"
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
    return calls


def _drain_huey() -> None:
    while task := HUEY.dequeue():
        HUEY.execute(task)


def test_order_lifecycle_events_reach_operator_channel_without_leaking_secrets(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    # 1. Payment confirmed -> loud card with order ref, paid amount, isolated Latin name, button.
    order, item = queued(buyer, plan, operator)
    _drain_huey()
    assert len(tg_calls) == 1
    paid = tg_calls[0]
    assert paid["chat_id"] == -100555444
    assert paid["silent"] is False
    assert "سفارش جدید پرداخت شد" in paid["text"]
    assert f"{LRI}{plan.product.name}{PDI}" in paid["text"]
    assert "<blockquote>" in paid["text"]
    assert paid["buttons"] and paid["buttons"][0][0]["url"].startswith("https://panel.example.test")

    # 2. Delivery recorded -> silent audit card with cost & profit, zero credential leakage.
    tg_calls.clear()
    deliver(item, operator, note=NOTE, actual_cost=Decimal("100000"))
    _drain_huey()
    assert len(tg_calls) == 1
    delivered = tg_calls[0]
    assert delivered["silent"] is True
    assert "تحویل ثبت شد" in delivered["text"]
    assert "سود این مورد" in delivered["text"]
    assert VALUE not in delivered["text"] and NOTE not in delivered["text"]

    # 3. Customer opens a warranty claim -> loud card with reason, zero ClaimDetail text.
    tg_calls.clear()
    private_detail = "account-note-99421"
    private_handle = "privatebuyerhandle"
    services.open_customer_claim(
        order_id=order.pk,
        item_id=item.pk,
        actor=buyer,
        expected_event_id=item.events.latest("pk").pk,
        reason=OrderItemEvent.ClaimReason.DETAILS,
        detail=private_detail,
        telegram=private_handle,
    )
    _drain_huey()
    assert len(tg_calls) == 1
    claim = tg_calls[0]
    assert claim["silent"] is False
    assert "درخواست تعویض جدید" in claim["text"]
    assert private_detail not in claim["text"] and private_handle not in claim["text"]
    assert claim["buttons"][0][0]["style"] == "danger"

    # 4. Replacement recorded -> silent card clearly marked as replacement.
    tg_calls.clear()
    services.replace_delivery(
        order_id=order.pk,
        item_id=item.pk,
        actor=operator,
        expected_event_id=item.events.latest("pk").pk,
        lines=(services.DeliveryLine("ایمیل", "new@example.test"),),
        note="جایگزین",
        expires_at=timezone.localdate() + timedelta(days=30),
        extra_cost=Decimal("50000"),
    )
    _drain_huey()
    assert len(tg_calls) == 1
    assert tg_calls[0]["silent"] is True
    assert "تعویض ثبت شد" in tg_calls[0]["text"]
    assert "new@example.test" not in tg_calls[0]["text"]


def test_customer_input_submitted_alerts_operator_loudly_without_exposing_input(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    order, item = waiting(buyer, plan, operator)
    _drain_huey()
    tg_calls.clear()

    buyer_email = "buyer.inbox@gmail.com"
    services.submit_customer_input(
        order_id=order.pk,
        item_id=item.pk,
        actor=buyer,
        expected_event_id=item.events.latest("pk").pk,
        customer_input=buyer_email,
    )
    _drain_huey()
    assert len(tg_calls) == 1
    assert tg_calls[0]["silent"] is False
    assert "اطلاعات مشتری ثبت شد" in tg_calls[0]["text"]
    assert buyer_email not in tg_calls[0]["text"]


def test_cancel_and_refund_events_and_non_https_panel_omits_button(
    tg_calls: list[dict[str, Any]], settings: Any, buyer: Any, plan: Any, operator: Any
) -> None:
    settings.PANEL_URL = "http://127.0.0.1:8000"
    order, item = queued(buyer, plan, operator)
    _drain_huey()
    assert tg_calls[0]["buttons"] is None

    tg_calls.clear()
    services.cancel_paid_item(
        order_id=order.pk,
        item_id=item.pk,
        actor=operator,
        expected_event_id=item.events.latest("pk").pk,
        reason=OrderItem.CancelReason.SUPPLY_FAILURE,
        note="ناموجود",
    )
    _drain_huey()
    assert len(tg_calls) == 1
    assert tg_calls[0]["silent"] is True
    assert "محصول لغو شد" in tg_calls[0]["text"]

    tg_calls.clear()
    refund = Refund.objects.get(order_item=item)
    payment_services.execute_refunds(
        order_id=order.pk,
        refund_ids=[refund.pk],
        actor=operator,
        amount=refund.amount,
        destination_kind=Refund.Destination.CARD,
        destination_last4="1234",
        bank_ref="REF987654321",
        executed_at=timezone.now(),
    )
    _drain_huey()
    assert len(tg_calls) == 1
    assert tg_calls[0]["silent"] is True
    assert "بازپرداخت واریز شد" in tg_calls[0]["text"]


def test_no_huey_task_is_queued_when_operator_channel_is_blank(
    settings: Any, buyer: Any, plan: Any, operator: Any
) -> None:
    settings.OPERATOR_TELEGRAM_CHAT_ID = None
    settings.TELEGRAM_BOT_TOKEN = ""
    HUEY.storage.flush_all()

    queued(buyer, plan, operator)
    queued_names = [t.name for t in HUEY.pending()]
    assert "send_operator_order_event" not in queued_names


def test_routine_panel_signin_is_silent_and_failed_signin_is_loud(
    tg_calls: list[dict[str, Any]],
) -> None:
    now = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    deliver_panel_sign_in_alert(
        event_id=1,
        account_label="09120000001",
        ip="127.0.0.1",
        outcome=PanelSignInEvent.Outcome.SIGNED_IN,
        used_backup_code=False,
        happened_at=now,
    )
    deliver_panel_sign_in_alert(
        event_id=2,
        account_label="09120000001",
        ip="198.51.100.2",
        outcome=PanelSignInEvent.Outcome.WRONG_CODE,
        used_backup_code=False,
        happened_at=now,
    )
    assert len(tg_calls) == 2
    assert tg_calls[0]["silent"] is True
    assert "<blockquote>" in tg_calls[0]["text"]
    assert f"<code>{LRI}127.0.0.1{PDI}</code>" in tg_calls[0]["text"]
    assert tg_calls[1]["silent"] is False
    assert "هشدار ورود ناموفق به پنل" in tg_calls[1]["text"]


def test_daily_report_summarizes_day_queues_health_and_dedupes_per_tehran_day(
    tg_calls: list[dict[str, Any]], buyer: Any, plan: Any, operator: Any
) -> None:
    # 23:30 Tehran on 2026-12-26 is 20:00 UTC.
    report_moment = datetime(2026, 12, 26, 20, 0, tzinfo=UTC)
    with time_machine.travel(datetime(2026, 12, 26, 10, 0, tzinfo=UTC), tick=False):
        _order1, item1 = queued(buyer, plan, operator)
        deliver(item1, operator, note=NOTE, actual_cost=Decimal("200000"))
        _order2, item2 = queued(buyer, plan, operator)
        item2.due_at = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
        item2.save(update_fields=["due_at"])
        _drain_huey()
        tg_calls.clear()

    supplier = SupplierSnapshot.objects.create(key="sup_daily", display_name="DailySup")
    SupplierAlert.objects.create(
        dedupe_key="daily-alert-1",
        kind=SupplierAlert.Kind.ALL_SUPPLY_OOS,
        severity=SupplierAlert.Severity.URGENT,
        supplier=supplier,
        title="توقف فروش",
        body_html="<b>توقف</b>",
    )
    MailCycleReading.objects.create(
        started_at=report_moment - timedelta(minutes=10),
        read_at=report_moment - timedelta(minutes=10),
        used=40,
        allowance=1000,
        outcome=MailCycleReading.Outcome.READ,
    )
    SmsCreditReading.objects.create(
        started_at=report_moment - timedelta(minutes=10),
        read_at=report_moment - timedelta(minutes=10),
        credit=Decimal("850.00"),
        outcome=SmsCreditReading.Outcome.READ,
    )

    with time_machine.travel(report_moment, tick=False):
        assert send_daily_events_report.call_local() is True
        # Second call on the same Tehran day is skipped by the cache guard.
        assert send_daily_events_report.call_local() is True

    assert len(tg_calls) == 1
    msg = tg_calls[0]["text"]
    assert tg_calls[0]["silent"] is True
    assert "گزارش روزانه‌ی پرم‌شاپ" in msg
    assert "سفارش پرداخت‌شده: ۲" in msg
    assert "تحویل‌شده: ۱" in msg
    assert "سود برآوردی تحویل‌های امروز" in msg
    assert "آماده‌ی تحویل: ۱ (۱ تأخیردار)" in msg
    assert "هشدار تأمین‌کننده خوانده‌نشده: ۱ (۱ مهم)" in msg
    assert "اعتبار پیامک: ۸۵۰" in msg
    assert "سهمیه‌ی باقی‌مانده‌ی ایمیل: ۹۶۰ از ۱۰۰۰" in msg
    assert VALUE not in msg and buyer.email not in msg
    assert tg_calls[0]["buttons"][0][0]["url"] == "https://panel.example.test/admin/"


def test_daily_report_empty_day_and_retry_after_telegram_failure(
    tg_calls: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    day = date(2026, 12, 26)
    msg, _ = operator_events.build_daily_report(
        day=day, now=datetime(2026, 12, 26, 20, 0, tzinfo=UTC)
    )
    assert "سفارش پرداخت‌شده: ۰" in msg
    assert "همه‌ی صف‌ها خالی است." in msg

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise telegram.TelegramError(502)

    working = telegram.send_message
    monkeypatch.setattr(telegram, "send_message", boom)
    assert operator_events.send_daily_report(day=day) is False

    # Failed delivery cleared its dedupe key so the next attempt sends cleanly.
    monkeypatch.setattr(telegram, "send_message", working)
    assert operator_events.send_daily_report(day=day) is True
    assert len(tg_calls) == 1
