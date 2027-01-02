import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from smtplib import (
    SMTPAuthenticationError,
    SMTPDataError,
    SMTPRecipientsRefused,
    SMTPSenderRefused,
    SMTPServerDisconnected,
)
from unittest.mock import patch

import pytest
import time_machine
from django.core import mail
from django.core.mail.backends.locmem import EmailBackend
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.core import events
from apps.core.formatting import format_jalali, to_persian_digits
from apps.core.models import MailAttempt
from apps.core.templatetags.fa import toman_plain
from apps.notifications import services
from apps.notifications.models import ConfirmationSweep, Notification
from apps.notifications.tests.test_telegram_messages import linked
from apps.notifications.tests.test_telegram_messages import telegram as telegram
from apps.orders import services as orders
from apps.orders import status as order_status
from apps.orders.tests.test_delivery import NOTE, VALUE, deliver, queued
from apps.orders.tests.test_input_clock import act, event_id
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_lifecycle_concurrency import in_connection
from apps.orders.tests.test_paid_cancellation import cancel, paid_order, tehran, warn
from apps.orders.tests.test_replacement import claim
from apps.payments.models import Refund
from apps.payments.services import execute_refunds, record_manual_payment

pytestmark = pytest.mark.django_db(transaction=True)


def rows(template):
    return Notification.objects.filter(template_name=template)


def test_one_payment_notice_and_one_request_per_item_after_commit(buyer, plan, operator):
    plan.telegram_required = True
    plan.save()
    order = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 2)])
    with transaction.atomic():
        payment = record_manual_payment(
            order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="PRIVATE-BANK"
        )
        assert not Notification.objects.exists()
    assert rows("payment_confirmed").count() == 1
    assert rows("input_requested").count() == 2
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="PRIVATE-BANK"
    )
    assert Notification.objects.count() == 3
    assert str(payment.pk) in rows("payment_confirmed").get().dedupe_key


def test_payment_rollback_leaves_no_notice(buyer, plan, operator):
    order = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 1)])
    with pytest.raises(RuntimeError), transaction.atomic():
        record_manual_payment(
            order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="PRIVATE-BANK"
        )
        raise RuntimeError("rollback")
    assert not Notification.objects.exists()
    assert order.items.get().status == "PENDING_PAYMENT"


def test_one_callback_failure_preserves_payment_and_other_callbacks(
    buyer, plan, operator, monkeypatch, caplog
):
    plan.telegram_required = True
    plan.save()
    order = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 1)])
    original = services.enqueue_event

    def enqueue(template, *args, **kwargs):
        if template == "payment_confirmed":
            raise ValueError("SECRET-CALLBACK-CONTENT")
        return original(template, *args, **kwargs)

    monkeypatch.setattr(events, "_consumer", enqueue)
    with caplog.at_level(logging.ERROR):
        record_manual_payment(
            order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="PRIVATE-BANK"
        )
    assert order.items.get().status == "AWAITING_INPUT"
    assert rows("input_requested").count() == 1
    assert "ValueError" in caplog.text
    assert "SECRET-CALLBACK-CONTENT" not in caplog.text
    assert not any(record.exc_info for record in caplog.records)


def test_lifecycle_notice_never_suppresses_the_purchase_record(buyer, plan, operator):
    order, _ = queued(buyer, plan, operator)
    assert rows("payment_confirmed").exists()
    assert services.discover_confirmations() == 1
    confirmation = rows("purchase_confirmation").get()
    assert confirmation.dedupe_key == f"purchase-confirmation:{order.pk}:email"
    assert services.discover_confirmations() == 0


def test_delivery_notification_contains_no_credential_material(buyer, plan, operator, settings):
    settings.SITE_URL = "https://shop.example.test"
    order, item = queued(buyer, plan, operator)
    orders.OrderItem.objects.filter(pk=item.pk).update(customer_input="SECRET-CUSTOMER-INPUT")
    deliver(item, operator, note=NOTE)
    row = rows("delivery_completed").get()
    url = settings.SITE_URL + reverse("order-detail", args=[order.order_number])
    for part in (row.subject, row.text_body, row.html_body):
        assert VALUE not in part and NOTE not in part and "SECRET-CUSTOMER-INPUT" not in part
    assert url in row.text_body and url in row.html_body
    # The page sends the code to the order email or by SMS, and nowhere else.
    step = "در صفحه‌ی سفارش کد را به ایمیل یا با پیامک بگیرید و همان‌جا وارد کنید."
    assert step in row.text_body and step in row.html_body
    assert "دسترسی ندارید" not in row.text_body + row.html_body
    assert row.recipient == order.placement_email


def test_replacement_delivery_is_a_new_occurrence_and_rejection_excludes_the_note(
    buyer, plan, operator
):
    _, item = queued(buyer, plan, operator)
    deliver(item, operator)
    claim(item, operator)
    act(orders.reject_claim, item, operator, answer="SECRET-ANSWER", note="SECRET-REJECTION")
    rejected = rows("replacement_rejected").get()
    for part in ("SECRET-REJECTION", "SECRET-ANSWER"):
        assert part not in rejected.subject + rejected.text_body + rejected.html_body
    assert "#order-requests" in rejected.text_body and "#order-requests" in rejected.html_body
    claim(item, operator)
    orders.replace_delivery(
        order_id=item.order_id,
        item_id=item.pk,
        actor=operator,
        expected_event_id=event_id(item),
        lines=[orders.DeliveryLine("رمز", "SECRET-REPLACEMENT")],
        note=NOTE,
        expires_at=None,
        extra_cost=Decimal(0),
    )
    assert rows("delivery_completed").count() == 2
    assert len(set(rows("delivery_completed").values_list("dedupe_key", flat=True))) == 2
    for row in rows("delivery_completed"):
        assert "SECRET-REPLACEMENT" not in row.text_body + row.html_body
    # Only the second one is news of a replacement, in its title and its text.
    first, second = rows("delivery_completed").order_by("pk")
    for part in (first.subject, first.text_body, first.html_body):
        assert "تعویض" not in part
    for part in (second.subject, second.text_body, second.html_body):
        assert "انجام شد" in part


def test_delivery_notice_names_the_keep_until_day_on_delivery_and_replacement_and_omits_when_uncertain(
    buyer, plan, operator, telegram
):
    linked(buyer)
    with tehran(2026, 11, 3):
        order, item = queued(buyer, plan, operator)
        deliver(item, operator, expires_at=date(2026, 12, 3))
    initial_day = format_jalali(date(2027, 1, 1))
    initial_email = rows("delivery_completed").get(channel="email")
    initial_bot = rows("delivery_completed").get(channel="telegram")
    for body in (initial_email.text_body, initial_email.html_body, initial_bot.text_body):
        assert initial_day in body and "حذف می‌شود" in body

    with tehran(2026, 11, 20):
        claim(item, operator)
        orders.replace_delivery(
            order_id=item.order_id,
            item_id=item.pk,
            actor=operator,
            expected_event_id=event_id(item),
            lines=[orders.DeliveryLine("رمز", "NEW-CRED")],
            note="",
            expires_at=date(2026, 12, 20),
            extra_cost=Decimal(0),
        )
    replacement_day = format_jalali(date(2027, 1, 18))
    replacement_email = rows("delivery_completed").filter(channel="email").order_by("-pk").first()
    replacement_bot = rows("delivery_completed").filter(channel="telegram").order_by("-pk").first()
    for body in (
        replacement_email.text_body,
        replacement_email.html_body,
        replacement_bot.text_body,
    ):
        assert replacement_day in body and initial_day not in body

    # When the day is not certain (e.g. an open claim or undelivered item), say nothing about it.
    undelivered_order, undelivered_item = queued(buyer, plan, operator)
    services.enqueue_event(
        "delivery_completed", 777001, undelivered_order.pk, item_id=undelivered_item.pk
    )
    uncertain_email = rows("delivery_completed").get(order=undelivered_order, channel="email")
    uncertain_bot = rows("delivery_completed").get(order=undelivered_order, channel="telegram")
    for body in (uncertain_email.text_body, uncertain_email.html_body, uncertain_bot.text_body):
        assert "حذف می‌شود" not in body and "نگهداری اطلاعات" not in body


def test_delay_freezes_the_new_deadline_and_excludes_operator_notes(buyer, plan, operator):
    _, item = queued(buyer, plan, operator)
    with transaction.atomic():
        moved = act(orders.delay_supply, item, operator, hours=2, note="SECRET-SUPPLIER-NOTE")
        promised = timezone.localtime(moved.due_at)
        orders.OrderItem.objects.filter(pk=item.pk).update(
            due_at=timezone.now() + timedelta(days=20)
        )
    row = rows("supply_delayed").get()
    frozen = (row.subject, row.text_body, row.html_body)
    assert "SECRET-SUPPLIER-NOTE" not in "".join(frozen)
    for part in (row.text_body, row.html_body):
        assert format_jalali(promised) in part
        assert to_persian_digits(promised.strftime("%H:%M")) in part
    services.send_due_notifications()
    sent = next(message for message in mail.outbox if message.subject == row.subject)
    assert (sent.subject, sent.body, sent.alternatives[0].content) == frozen


def test_cancelled_is_owed_and_refunded_is_only_after_execution(buyer, plan, operator):
    order, item = queued(buyer, plan, operator)
    cancel(item, operator, note="SECRET-CANCELLATION")
    cancelled = rows("item_cancelled").get()
    assert "در انتظار بازگشت وجه" in cancelled.text_body
    assert "واریز شد" not in cancelled.subject
    assert "SECRET-CANCELLATION" not in cancelled.text_body + cancelled.html_body
    assert not rows("item_refunded").exists()
    refund = Refund.objects.get(order_item=item)
    execute_refunds(
        order_id=order.pk,
        refund_ids=[refund.pk],
        actor=operator,
        amount=refund.amount,
        destination_kind="card",
        destination_last4="2468",
        bank_ref="SECRET-TRANSFER-REF",
        executed_at=timezone.now(),
    )
    refunded = rows("item_refunded").get()
    assert "واریز شد" in refunded.subject
    assert "تومان را به حسابتان برگرداندیم." in refunded.text_body
    for row in (cancelled, refunded):
        assert "SECRET-TRANSFER-REF" not in row.text_body + row.html_body
        assert "2468" not in row.text_body + row.html_body


@pytest.mark.parametrize("path", ["customer", "operator", "expiry"])
def test_an_unpaid_cancellation_is_one_message_for_the_whole_order(
    buyer, plan, operator, telegram, path
):
    from apps.catalog.models import Plan, Product

    linked(buyer)
    second_product = Product.objects.create(
        category=plan.product.category,
        name="گیفت کارت ۱۰ دلاری Apple",
        slug=f"apple-gift-{path}",
        delivery_hours=12,
        status="active",
    )
    second_plan = Plan.objects.create(
        product=second_product,
        title="۱۰ دلاری",
        input_type=Plan.InputType.NONE,
        telegram_required=False,
        cost_price=Decimal("400000"),
        sale_price=Decimal("500000"),
    )
    order = orders.place_order(
        user=buyer,
        lines=[orders.OrderLine(plan, 1), orders.OrderLine(second_plan, 1)],
    )
    if path == "customer":
        orders.cancel_unpaid_order(order_id=order.pk, actor=buyer)
    elif path == "operator":
        orders.cancel_unpaid_order(order_id=order.pk, actor=operator, note="مشتری خواست")
    else:
        orders.Order.objects.filter(pk=order.pk).update(
            unpaid_expires_at=timezone.now() - timedelta(minutes=1)
        )
        assert orders.expire_unpaid_orders() == 1
    # One cancellation the customer lived through: one email and one bot message, not one per unit.
    email = rows("item_cancelled").get(channel="email")
    bot = rows("item_cancelled").get(channel="telegram")
    assert email.recipient == order.placement_email
    assert email.subject == f"سفارش {to_persian_digits(order.order_number)} لغو شد"
    said = {
        "expiry": "مهلت ۲۴ ساعته‌ی پرداخت تمام شد.",
        "operator": "پشتیبانی سفارش را پیش از ثبت پرداخت لغو کرد.",
        "customer": "این سفارش را پیش از ثبت پرداخت لغو کردید.",
    }[path]
    state = "پایان مهلت پرداخت" if path == "expiry" else "لغوشده"
    from django.utils.html import strip_tags

    for body in (email.text_body, strip_tags(email.html_body), bot.text_body):
        assert "در انتظار واریز" not in body and "بازگشت وجه" not in body
        assert said in body and state in body
        assert "سرویس نمونه" in body and "گیفت کارت ۱۰ دلاری Apple" in body
    for body in (email.text_body, strip_tags(email.html_body), bot.text_body):
        assert "اگر مبلغی واریز کرده‌اید" in body
        if path == "operator":
            assert "دلیل لغو را بدانید" in body


def test_unpaid_cancellation_uses_triggering_items_reason_and_keeps_all_products(
    buyer, plan, operator, telegram
):
    """On a legacy order whose first item was cancelled earlier for a different reason,
    cancelling the remaining unpaid item must report the triggering item's reason while
    keeping every product on the order."""
    from django.utils.html import strip_tags

    from apps.catalog.models import Plan, Product
    from apps.orders.models import OrderItem

    linked(buyer)
    second_product = Product.objects.create(
        category=plan.product.category,
        name="اشتراک یک‌ماهه‌ی ChatGPT Plus",
        slug="chatgpt-legacy-cancel",
        delivery_hours=12,
        status="active",
    )
    second_plan = Plan.objects.create(
        product=second_product,
        title="۱ ماهه",
        input_type=Plan.InputType.NONE,
        telegram_required=False,
        cost_price=Decimal("400000"),
        sale_price=Decimal("500000"),
    )
    order = orders.place_order(
        user=buyer,
        lines=[orders.OrderLine(plan, 1), orders.OrderLine(second_plan, 1)],
    )
    first_item = order.items.order_by("pk").first()
    OrderItem.objects.filter(pk=first_item.pk).update(
        status=OrderItem.Status.CANCELLED,
        cancel_reason=OrderItem.CancelReason.CUSTOMER_BEFORE_PAYMENT,
    )

    orders.cancel_unpaid_order(order_id=order.pk, actor=operator, note="لغو باقی سفارش")

    email = rows("item_cancelled").get(channel="email")
    bot = rows("item_cancelled").get(channel="telegram")
    assert email.recipient == order.placement_email
    for body in (email.text_body, strip_tags(email.html_body), bot.text_body):
        assert "پشتیبانی سفارش را پیش از ثبت پرداخت لغو کرد." in body
        assert "لغو کردید" not in body
        assert "به درخواست شما" not in body
        assert "بازگشت وجه" not in body
        assert "سرویس نمونه" in body and "اشتراک یک‌ماهه‌ی ChatGPT Plus" in body


def test_unpaid_cancellation_without_a_matching_event_never_falls_back_to_first_item(
    buyer, plan, operator
):
    """If the event lookup misses, enqueue_event must not borrow items[0]'s older reason."""
    from apps.orders.models import OrderItem

    order = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 2)])
    first_item = order.items.order_by("pk").first()
    OrderItem.objects.filter(pk=first_item.pk).update(
        status=OrderItem.Status.CANCELLED,
        cancel_reason=OrderItem.CancelReason.CUSTOMER_BEFORE_PAYMENT,
    )

    row = services.enqueue_event("item_cancelled", 999999999, order.pk)
    assert row is not None
    for body in (row.text_body, row.html_body):
        assert "پرداختی برای این سفارش ثبت نشده بود." in body
        assert "لغو کردید" not in body


def test_cancellation_and_refund_messages_distinguish_unpaid_owed_sent_and_zero(
    buyer, plan, operator
):
    """Unpaid cancellation, paid refund owed, refund sent and paid zero-refund each state
    the right recipient, amount, trigger and next action in both email parts."""
    unpaid = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 1)])
    orders.cancel_unpaid_order(order_id=unpaid.pk, actor=buyer)
    unpaid_row = rows("item_cancelled").get(order=unpaid)
    assert unpaid_row.recipient == unpaid.placement_email
    for body in (unpaid_row.text_body, unpaid_row.html_body):
        assert "این سفارش را پیش از ثبت پرداخت لغو کردید." in body
        assert "اگر مبلغی واریز کرده‌اید" in body
        assert "بازگشت وجه" not in body and "تومان" not in body

    owed_order, owed_item = queued(buyer, plan, operator)
    cancel(owed_item, operator)
    owed_refund = Refund.objects.get(order_item=owed_item)
    owed_row = rows("item_cancelled").get(order=owed_order)
    assert owed_row.recipient == owed_order.placement_email
    for body in (owed_row.text_body, owed_row.html_body):
        assert toman_plain(owed_refund.amount) in body
        assert "را تهیه کنیم" in body and owed_item.product_snapshot["name"] in body
        assert "شماره‌ی کارت یا شبای حسابی به نام خودتان" in body

    execute_refunds(
        order_id=owed_order.pk,
        refund_ids=[owed_refund.pk],
        actor=operator,
        amount=owed_refund.amount,
        destination_kind="card",
        destination_last4="2468",
        bank_ref="SECRET-REF",
        executed_at=timezone.now(),
    )
    sent_row = rows("item_refunded").get(order=owed_order)
    assert sent_row.recipient == owed_order.placement_email
    for body in (sent_row.text_body, sent_row.html_body):
        assert f"{toman_plain(owed_refund.amount)} تومان را به حسابتان برگرداندیم." in body
        assert "شماره‌ی کارت یا شبای" not in body

    type(plan.product).objects.filter(pk=plan.product_id).update(warranty="full_period")
    type(plan).objects.filter(pk=plan.pk).update(sale_price=Decimal("1"))
    plan.refresh_from_db()
    with tehran(2026, 11, 3):
        zero_order, zero_item = queued(buyer, plan, operator)
        deliver(zero_item, operator, expires_at=date(2026, 12, 2))
    with tehran(2026, 12, 2):
        claim(zero_item, operator, reason="stopped_early")
        cancel(zero_item, operator, "warranty_refund")
    zero_row = rows("item_cancelled").get(order=zero_order)
    assert zero_row.recipient == zero_order.placement_email
    assert not Refund.objects.filter(order_item=zero_item).exists()
    for body in (zero_row.text_body, zero_row.html_body):
        assert "این خرید بازگشت وجهی ندارد." in body
        assert "شماره‌ی کارت یا شبای" not in body


def test_the_mail_of_unpaid_orders_waits_for_its_own_share_and_holds_no_other(
    buyer, plan, operator
):
    with time_machine.travel(timezone.now(), tick=False) as clock:
        withdrawn = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 1)])
        orders.cancel_unpaid_order(order_id=withdrawn.pk, actor=buyer)
        second = User.objects.create_user("second@example.test")
        unpaid = orders.place_order(user=second, lines=[orders.OrderLine(plan, 1)])
        services.discover_confirmations()
        MailAttempt.objects.bulk_create(
            MailAttempt(template=template, recipient_hash="a" * 64, status="accepted")
            for template in ("purchase_confirmation", "item_cancelled")
            for _ in range(45)
        )
        clock.shift(1)
        refunded, item = queued(buyer, plan, operator)
        cancel(item, operator)
        paid, _ = queued(buyer, plan, operator)
        services.discover_confirmations()
        assert services.send_due_notifications() == 4
        sent = Notification.objects.filter(status="sent")
        assert set(sent.values_list("order", "template_name")) == {
            (refunded.pk, "payment_confirmed"),
            (refunded.pk, "item_cancelled"),
            (paid.pk, "purchase_confirmation"),
            (paid.pk, "payment_confirmed"),
        }
        again = timezone.now() + timedelta(minutes=15)
        waiting = Notification.objects.filter(status="pending")
        assert set(
            waiting.values_list("order", "template_name", "attempts", "next_attempt_at")
        ) == {
            (withdrawn.pk, "purchase_confirmation", 0, again),
            (withdrawn.pk, "item_cancelled", 0, again),
            (unpaid.pk, "purchase_confirmation", 0, again),
        }
        # Neither a refused attempt a quarter of an hour nor a pause of all mail.
        assert not MailAttempt.objects.filter(status="blocked").exists()
        assert ConfirmationSweep.objects.get().quota_wait_until is None
        clock.shift(timedelta(hours=24))
        assert services.send_due_notifications() == 2


def test_the_mail_of_a_long_outage_leaves_room_for_the_orders_after_it(
    buyer, plan, operator, monkeypatch
):
    monkeypatch.setattr(services, "_LATE_A_DAY", 2)
    reach = EmailBackend.open

    def out_of_reach(self):
        raise ConnectionRefusedError(111, "refused")

    def mails(order):
        services.discover_confirmations()
        return Notification.objects.filter(order=order).exclude(status="sent").count()

    monkeypatch.setattr(EmailBackend, "open", out_of_reach)
    with time_machine.travel(timezone.now(), tick=False) as clock:
        before = [queued(buyer, plan, operator)[0] for _ in range(2)]
        assert [mails(order) for order in before] == [2, 2]
        services.send_due_notifications()
        clock.shift(timedelta(days=1))
        after, _ = queued(buyer, plan, operator)
        assert mails(after) == 2
        monkeypatch.setattr(EmailBackend, "open", reach)
        assert services.send_due_notifications() == 4
        assert mails(after) == 0
        waiting = Notification.objects.exclude(status="sent")
        assert {row.next_attempt_at - timezone.now() for row in waiting} == {timedelta(minutes=15)}
        clock.shift(timedelta(hours=23))
        assert services.send_due_notifications() == 0
        clock.shift(timedelta(hours=1))
        assert services.send_due_notifications() == 2


def test_each_notice_names_its_state_in_words_and_colour(buyer, plan, operator, telegram):
    linked(buyer)
    delivered, item = queued(buyer, plan, operator)
    deliver(item, operator, note=NOTE)
    owed, owed_item = queued(buyer, plan, operator)
    cancel(owed_item, operator)
    refund = Refund.objects.get(order_item=owed_item)
    execute_refunds(
        order_id=owed.pk,
        refund_ids=[refund.pk],
        actor=operator,
        amount=refund.amount,
        destination_kind="card",
        destination_last4="6037",
        bank_ref="SECRET-TRANSFER-REF",
        executed_at=timezone.now(),
    )
    withdrawn = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 1)])
    orders.cancel_unpaid_order(order_id=withdrawn.pk, actor=buyer)
    cases = [
        ("payment_confirmed", delivered, "queued"),
        ("delivery_completed", delivered, "delivered"),
        ("item_cancelled", owed, "refund_owed"),
        ("item_refunded", owed, "refunded"),
        ("item_cancelled", withdrawn, "cancelled"),
    ]
    assert {order_status.STATES[state][1] for _, _, state in cases} == set(
        order_status.EMAIL_TONES
    ), "positive control: every tone is shown once"
    for template, order, state in cases:
        label, tone = order_status.STATES[state]
        found = rows(template).filter(order=order)
        email, bot = found.get(channel="email"), found.get(channel="telegram")
        assert (
            f"وضعیت: {label}" in email.text_body
            and f"وضعیت</th><td><mark><b>{label}</b></mark>" in bot.text_body
        )
        background, color, border = order_status.EMAIL_TONES[tone]
        assert label in email.html_body
        assert f"background:{background}" in email.html_body
        assert f"color:{color}" in email.html_body and border in email.html_body


@pytest.mark.parametrize("historical", [False, True])
def test_event_address_is_frozen_with_an_old_order_fallback(buyer, plan, operator, historical):
    order = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 1)])
    if historical:
        orders.Order.objects.filter(pk=order.pk).update(placement_email="")
    buyer.email = "current@example.test"
    buyer.save(update_fields=["email"])
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="PRIVATE-BANK"
    )
    row = rows("payment_confirmed").get()
    expected = "current@example.test" if historical else "buyer@example.test"
    assert row.recipient == expected
    buyer.email = "later@example.test"
    buyer.save(update_fields=["email"])
    services.send_due_notifications()
    assert mail.outbox[0].to == [expected]


@pytest.mark.parametrize(
    "error,permanent",
    [
        (SMTPRecipientsRefused({"PRIVATE": (550, b"SECRET-SMTP")}), True),
        # A DATA or sender 5xx can be account-wide, such as an unverified sender domain.
        (SMTPDataError(550, b"SECRET-SMTP"), False),
        (SMTPSenderRefused(550, b"SECRET-SMTP", "PRIVATE"), False),
        (SMTPDataError(450, b"SECRET-SMTP"), False),
        (SMTPRecipientsRefused({"PRIVATE": (450, b"SECRET-SMTP")}), False),
        (SMTPServerDisconnected("SECRET-SMTP"), False),
    ],
)
def test_lifecycle_retry_classification_keeps_only_safe_error_facts(
    buyer, plan, operator, error, permanent, caplog
):
    queued(buyer, plan, operator)
    with patch("apps.notifications.services.send_templated_email", side_effect=error):
        assert services.send_due_notifications() == 0
    row = rows("payment_confirmed").get()
    assert row.attempts == 1
    assert row.status == ("failed" if permanent else "pending")
    assert (row.next_attempt_at is None) == permanent
    assert row.last_error_class == type(error).__name__
    assert "SECRET-SMTP" not in caplog.text + row.last_error_class


def test_a_rejected_smtp_login_takes_the_retry_ladder(buyer, plan, operator, monkeypatch):
    queued(buyer, plan, operator)

    def refuse(self):
        raise SMTPAuthenticationError(535, b"SECRET-SMTP")

    monkeypatch.setattr(EmailBackend, "open", refuse)
    assert services.send_due_notifications() == 0
    row = rows("payment_confirmed").get()
    assert (row.status, row.attempts, row.smtp_code) == ("pending", 1, 535)
    assert row.next_attempt_at is not None


def test_concurrent_enqueue_uses_one_occurrence(buyer, plan, operator):
    from queue import Queue

    order, item = queued(buyer, plan, operator)
    occurrence = item.events.latest("pk").pk
    pids = Queue()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                in_connection,
                pids,
                partial(
                    services.enqueue_event,
                    "delivery_completed",
                    occurrence,
                    order.pk,
                    item_id=item.pk,
                ),
            )
            for _ in range(2)
        ]
        for future in futures:
            future.result(timeout=20)
    assert rows("delivery_completed").count() == 1


def test_no_events_are_backfilled_when_the_worker_runs(buyer, plan, operator):
    order, item = queued(buyer, plan, operator)
    Notification.objects.all().delete()
    services.discover_confirmations()
    services.send_due_notifications()
    assert Notification.objects.filter(order=order).count() == 1
    assert rows("purchase_confirmation").exists()


def test_delivery_failure_rolls_back_its_callback(buyer, plan, operator):
    _, item = queued(buyer, plan, operator)
    with patch("apps.orders.models.DeliveryField.objects.bulk_create", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            deliver(item, operator)
    assert not rows("delivery_completed").exists()
    assert rows("payment_confirmed").count() == 1


def test_quota_cooldown_covers_both_message_kinds_without_spending_attempts(buyer, plan, operator):
    from apps.core.email_log import MailQuotaExceeded
    from apps.notifications.models import ConfirmationSweep

    queued(buyer, plan, operator)
    services.discover_confirmations()
    with patch("apps.notifications.services.send_templated_email", side_effect=MailQuotaExceeded):
        assert services.send_due_notifications() == 0
    assert Notification.objects.count() == 2
    assert set(Notification.objects.values_list("attempts", flat=True)) == {0}
    wait = ConfirmationSweep.objects.get().quota_wait_until
    assert set(Notification.objects.values_list("next_attempt_at", flat=True)) == {wait}


def test_every_message_projects_only_safe_facts(buyer, plan, operator, settings):
    order, item = queued(buyer, plan, operator)
    snapshot = dict(item.product_snapshot)
    snapshot["usage_notes"] = "SECRET-PRODUCT-NOTE"
    orders.OrderItem.objects.filter(pk=item.pk).update(
        customer_input="SECRET-INPUT", product_snapshot=snapshot
    )
    for index, template in enumerate(Notification.Template.values):
        if template == "customer_claim":
            from apps.orders.tests.test_customer_claim import delivered, submit

            settings.OPERATOR_ALERT_EMAIL = "operator@example.test"
            claim_order, claim_item = delivered(buyer, plan, operator)
            submit(claim_item, buyer)
            row = rows("customer_claim").get(order=claim_order)
            parts = row.subject + row.text_body + row.html_body
            assert "SECRET-INPUT" not in parts and "SECRET-PRODUCT-NOTE" not in parts
            continue
        if template in ("purchase_confirmation", "refund_returned"):
            continue  # Each has its own event: a refund that came back is in test_returned_transfer.
        row = services.enqueue_event(
            template,
            900000 + index,
            order.pk,
            item_id=None if template == "payment_confirmed" else item.pk,
            due_at=timezone.now(),
        )
        parts = row.subject + row.text_body + row.html_body
        assert "SECRET-INPUT" not in parts and "SECRET-PRODUCT-NOTE" not in parts


def test_missing_consumer_is_logged_without_breaking_the_action(
    buyer, plan, operator, monkeypatch, caplog
):
    order = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 1)])
    monkeypatch.setattr(events, "_consumer", None)
    with caplog.at_level(logging.ERROR, logger="apps.core.events"):
        record_manual_payment(
            order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="PRIVATE-BANK"
        )
    assert order.items.get().status == "QUEUED"
    assert "RuntimeError" in caplog.text
    assert not Notification.objects.exists()


def test_a_missing_details_notice_marks_the_reason_under_the_numbered_item_title(
    buyer, plan, operator, telegram
):
    linked(buyer)
    with tehran(2026, 11, 3):
        order, item = queued(buyer, plan, operator, telegram=True)
    warn(item)
    with tehran(2026, 11, 24):
        cancel(item, operator, "input_timeout")

    body = rows("item_cancelled").get(channel="telegram").text_body
    assert f"لغو خرید در سفارش {to_persian_digits(order.order_number)}</h2>" in body
    assert (
        f"اطلاعات فعال‌سازی {item.product_snapshot['name']} تا پایان مهلت به دستمان نرسید." in body
    )


def test_a_paid_cancellation_announces_its_own_refund_not_the_order_total(
    buyer, plan, operator, telegram
):
    linked(buyer)
    plan.max_quantity = 2
    plan.save()
    order, items = paid_order(buyer, operator, [orders.OrderLine(plan, 2)])
    cancel(items[0], operator)
    refund = Refund.objects.get(order_item=items[0])
    assert refund.amount < order.total_amount, "positive control: one unit of two"
    found = rows("item_cancelled").filter(order=order)
    for row in (found.get(channel="email"), found.get(channel="telegram")):
        body = row.text_body + row.html_body
        assert toman_plain(refund.amount) in body, body
        assert toman_plain(order.total_amount) not in body


def test_a_prorated_refund_that_rounds_to_zero_does_not_call_the_purchase_free(
    buyer, plan, operator, telegram, client
):
    linked(buyer)
    type(plan.product).objects.filter(pk=plan.product_id).update(warranty="full_period")
    type(plan).objects.filter(pk=plan.pk).update(sale_price=1)
    plan.refresh_from_db()
    with tehran(2026, 11, 3):
        order, item = queued(buyer, plan, operator)
        deliver(item, operator, expires_at=date(2026, 12, 2))
    with tehran(2026, 12, 2):
        claim(item, operator, reason="stopped_early")
        client.force_login(operator)
        url = reverse("admin:orders_order_deliver", args=[order.pk, item.pk])
        panel = client.get(url).content.decode()
        cancel(item, operator, "warranty_refund")

    assert item.paid_amount == 1
    assert "مبلغ بازپرداخت: ندارد." in panel
    assert "مبلغ پرداختی این محصول صفر بود" not in panel
    assert not Refund.objects.filter(order_item=item).exists()
    notices = rows("item_cancelled").filter(order=order)
    assert notices.count() == 2
    for row in notices:
        assert "این خرید بازگشت وجهی ندارد." in row.text_body
        assert "مبلغ پرداختی این خرید صفر بود" not in row.text_body
        if row.html_body:
            assert "مبلغ پرداختی این خرید صفر بود" not in row.html_body
