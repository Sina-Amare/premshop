import queue
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from apps.core.formatting import format_jalali
from apps.notifications import services
from apps.notifications import tasks as notification_tasks
from apps.notifications.models import Notification
from apps.notifications.tests.test_telegram_messages import linked
from apps.notifications.tests.test_telegram_messages import telegram as telegram
from apps.orders import services as order_services
from apps.orders.models import OrderItem
from apps.orders.operator_events import build_daily_report
from apps.orders.tests.test_delivery import deliver, queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_lifecycle_concurrency import in_connection
from apps.orders.tests.test_paid_cancellation import tehran
from apps.orders.tests.test_replacement import claim, replace

pytestmark = pytest.mark.django_db(transaction=True)

ENDS = date(2026, 12, 8)


def renewable(plan, flag=True):
    type(plan.product).objects.filter(pk=plan.product_id).update(renewable=flag)


def delivered(buyer, plan, operator, ends=ENDS):
    with tehran(2026, 11, 1):
        order, item = queued(buyer, plan, operator)
        deliver(item, operator, expires_at=ends)
    return order, item


def reminders():
    return Notification.objects.filter(template_name="renewal_reminder")


def run_on(day):
    with tehran(day.year, day.month, day.day):
        return services.queue_renewal_reminders()


@pytest.mark.parametrize("day, heading", [(date(2026, 12, 1), "یک هفته"), (ENDS, "امروز")])
def test_a_renewable_subscription_is_reminded_a_week_ahead_and_on_its_last_day(
    buyer, plan, operator, day, heading
):
    renewable(plan)
    order, item = delivered(buyer, plan, operator)
    run_on(day)
    row = reminders().get()
    assert row.channel == "email" and row.recipient == buyer.email and row.order_id == order.pk
    for body in (row.text_body, row.html_body):
        assert f"/account/orders/{order.order_number}/#renew-{item.pk}" in body
        assert format_jalali(ENDS) in body
        assert item.product_snapshot["name"] in body
    assert heading in row.subject + row.html_body


@pytest.mark.parametrize("day", [date(2026, 11, 30), date(2026, 12, 6), date(2026, 12, 9)])
def test_no_reminder_on_any_other_day(buyer, plan, operator, day):
    renewable(plan)
    delivered(buyer, plan, operator)
    run_on(day)
    assert not reminders().exists()


def test_the_week_ahead_reminder_waits_for_a_supplier_and_goes_out_once(buyer, plan, operator):
    renewable(plan)
    delivered(buyer, plan, operator)
    left = type(plan).objects.filter(pk=plan.pk)
    left.update(supplier_stock=0)
    run_on(date(2026, 12, 1))
    assert not reminders().exists()
    left.update(supplier_stock=4)
    run_on(date(2026, 12, 3))
    row = reminders().get()
    assert "۵ روز تا پایان اشتراک" in row.text_body and "۵ روز تا پایان اشتراک" in row.html_body
    assert "یک هفته" not in row.text_body + row.html_body
    run_on(date(2026, 12, 4))
    assert reminders().count() == 1
    run_on(ENDS)
    assert reminders().count() == 2


def test_no_reminder_for_a_product_that_cannot_be_renewed(buyer, plan, operator):
    renewable(plan, False)
    delivered(buyer, plan, operator)
    run_on(ENDS)
    assert not reminders().exists()


@pytest.mark.parametrize("product, own, sent", [(False, True, 1), (True, False, 0)])
def test_a_plans_own_answer_on_renewing_decides(buyer, plan, operator, product, own, sent):
    renewable(plan, product)
    delivered(buyer, plan, operator)
    type(plan).objects.filter(pk=plan.pk).update(renewable=own)
    run_on(ENDS)
    assert reminders().count() == sent
    # The owner's report of the day counts the same subscriptions.
    with tehran(ENDS.year, ENDS.month, ENDS.day):
        assert ("رو به پایان" in build_daily_report()[0]) == bool(sent)


@pytest.mark.parametrize("change", [{"is_available": False}, {"stock_quantity": 0}])
def test_no_reminder_while_the_order_page_offers_no_renewal(buyer, plan, operator, change):
    renewable(plan)
    delivered(buyer, plan, operator)
    type(plan).objects.filter(pk=plan.pk).update(**change)
    run_on(ENDS)
    assert not reminders().exists()


@pytest.mark.parametrize(
    "status, reason",
    [
        ("QUEUED", None),
        ("REPLACEMENT_REQUESTED", None),
        ("CANCELLED", "operator"),
    ],
)
def test_no_reminder_for_an_item_that_is_not_delivered(buyer, plan, operator, status, reason):
    renewable(plan)
    _, item = delivered(buyer, plan, operator)
    OrderItem.objects.filter(pk=item.pk).update(status=status, cancel_reason=reason)
    run_on(ENDS)
    assert not reminders().exists()


def test_a_second_run_queues_nothing_new(buyer, plan, operator, telegram):
    renewable(plan)
    linked(buyer)
    delivered(buyer, plan, operator)
    run_on(ENDS)
    first = set(reminders().values_list("dedupe_key", flat=True))
    assert len(first) == 2
    run_on(ENDS)
    assert set(reminders().values_list("dedupe_key", flat=True)) == first


def test_the_week_ahead_and_last_day_reminders_are_separate_occurrences(buyer, plan, operator):
    renewable(plan)
    delivered(buyer, plan, operator)
    run_on(date(2026, 12, 1))
    run_on(ENDS)
    assert reminders().count() == 2


def test_two_concurrent_runs_queue_one_reminder(buyer, plan, operator):
    renewable(plan)
    delivered(buyer, plan, operator)
    with tehran(2026, 12, 8), ThreadPoolExecutor(max_workers=2) as pool:
        pids: queue.Queue = queue.Queue()
        runs = [pool.submit(in_connection, pids, services.queue_renewal_reminders) for _ in "ab"]
        [run.result() for run in runs]
    assert reminders().count() == 1


def test_a_linked_buyer_gets_telegram_first_and_the_email_held(buyer, plan, operator, telegram):
    renewable(plan)
    linked(buyer)
    order, item = delivered(buyer, plan, operator)
    run_on(ENDS)
    chat = reminders().get(channel="telegram")
    email = reminders().get(channel="email")
    assert chat.chat_id == 555 and chat.status == "pending"
    assert email.status == "held" and email.next_attempt_at == chat.created_at + (
        services._FALLBACK_DELAY
    )
    assert format_jalali(ENDS) in chat.text_body
    with tehran(2026, 12, 8):
        services.send_due_telegram()
    urls = [buttons[0][0]["url"] for _, text, buttons in telegram.sent if text == chat.text_body]
    assert len(urls) == 1
    assert urls[0].endswith(f"/account/orders/{order.order_number}/#renew-{item.pk}")
    email.refresh_from_db()
    assert email.status == "skipped"


def test_an_unlinked_buyer_gets_the_email_only(buyer, plan, operator, telegram):
    renewable(plan)
    delivered(buyer, plan, operator)
    run_on(ENDS)
    assert list(reminders().values_list("channel", "status")) == [("email", "pending")]


def test_the_daily_job_runs_the_reminders(buyer, plan, operator):
    renewable(plan)
    delivered(buyer, plan, operator)
    with tehran(2026, 12, 1):
        notification_tasks.remind_renewals.call_local()
    assert reminders().count() == 1


def test_the_reminder_migration_reverses_with_a_reminder_row(buyer, plan, operator):
    renewable(plan)
    delivered(buyer, plan, operator)
    run_on(ENDS)
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    before = [("notifications", "0008_hold_email_fallbacks")]
    try:
        executor.migrate(before)
        old = executor.loader.project_state(before).apps.get_model("notifications", "Notification")
        assert not old.objects.filter(template_name="renewal_reminder").exists()
        assert old.objects.exists(), "the other notices stay"
    finally:
        MigrationExecutor(connection).migrate(leaves)
    run_on(ENDS)
    assert reminders().count() == 1


def test_a_subscription_already_renewed_gets_no_reminder(buyer, plan, operator):
    # The newer purchase extends the account; reminding about the old end date would ask
    # the buyer to pay for the same days twice.
    renewable(plan)
    _, item = delivered(buyer, plan, operator)
    with tehran(2026, 11, 20):
        _, renewal = queued(buyer, plan, operator)
    OrderItem.objects.filter(pk=renewal.pk).update(renews=item)
    run_on(date(2026, 12, 1))
    assert not reminders().exists()


@pytest.mark.parametrize(
    "queued_on, sent_on, renewed, goes",
    [
        (date(2026, 12, 1), date(2026, 12, 4), False, True),
        (date(2026, 12, 1), date(2026, 12, 4), True, False),
        (date(2026, 12, 1), ENDS, False, False),
        (date(2026, 12, 1), date(2026, 12, 9), False, False),
        (ENDS, ENDS, False, True),
        (ENDS, date(2026, 12, 9), False, False),
    ],
)
def test_a_reminder_held_back_goes_only_while_it_is_still_true(
    buyer, plan, operator, telegram, queued_on, sent_on, renewed, goes
):
    # A spent mail allowance or a Telegram outage can hold a reminder for days.
    renewable(plan)
    linked(buyer)
    _, item = delivered(buyer, plan, operator)
    if renewed:
        with tehran(2026, 11, 20):
            _, renewal = queued(buyer, plan, operator)
    run_on(queued_on)
    if renewed:
        OrderItem.objects.filter(pk=renewal.pk).update(renews=item)
    Notification.objects.exclude(template_name="renewal_reminder").update(status="sent")
    reminders().update(status="pending")
    with tehran(sent_on.year, sent_on.month, sent_on.day):
        reminders().update(next_attempt_at=timezone.now())
        sent = services.send_due_notifications() + services.send_due_telegram()
    assert sent == (2 if goes else 0)
    assert set(reminders().values_list("status", flat=True)) == {"sent" if goes else "failed"}


@pytest.mark.parametrize("change", ["replaced", "refunded"])
def test_a_reminder_held_back_is_dropped_when_its_subscription_changed(
    buyer, plan, operator, change
):
    renewable(plan)
    order, item = delivered(buyer, plan, operator)
    run_on(date(2026, 12, 1))
    Notification.objects.exclude(template_name="renewal_reminder").update(status="sent")
    with tehran(2026, 12, 2):
        claim(item, operator)
        if change == "replaced":
            replace(item, operator, expires_at=date(2027, 1, 20))
        else:
            order_services.cancel_paid_item(
                order_id=order.pk,
                item_id=item.pk,
                actor=operator,
                expected_event_id=item.events.latest("pk").pk,
                reason="warranty_refund",
                note="تأمین‌کننده جایگزین نداد",
            )
    with tehran(2026, 12, 4):
        services.send_due_notifications()
    assert reminders().get().last_error_class == "superseded"
