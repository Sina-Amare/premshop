import logging
import queue
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import OperationalError, connection, transaction
from django.urls import reverse
from django.utils import timezone
from huey.contrib.djhuey import HUEY
from time_machine import travel

from apps.accounts.models import User
from apps.accounts.tests.test_telegram_link import framed
from apps.core import telegram as telegram_api
from apps.core import telegram_emoji as emoji
from apps.core.email_log import MailQuotaExceeded
from apps.notifications import services
from apps.notifications import tasks as notification_tasks
from apps.notifications.models import ConfirmationSweep, Notification
from apps.notifications.tasks import send_order_notifications
from apps.orders import services as orders
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_lifecycle_concurrency import in_connection
from apps.payments.services import record_manual_payment

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def telegram(settings, monkeypatch):
    settings.TELEGRAM_BOT_TOKEN = (
        "123456789:AAEexampleSECRETexampleSECRETexample12"  # noqa: S105  # nosec B105
    )
    fake = SimpleNamespace(sent=[], effects=[], error=None, out_of_reach=None)

    def send_message(chat_id, text, **kwargs):
        assert kwargs.get("rich") is True, "a notice goes as a rich message"
        fake.sent.append((chat_id, text, kwargs.get("buttons")))
        fake.effects.append(kwargs.get("effect_id"))
        if fake.error:
            raise fake.error
        return {"message_id": 1}

    def call(method, payload):
        if fake.out_of_reach:
            raise fake.out_of_reach
        return {}

    monkeypatch.setattr(telegram_api, "send_message", send_message)
    monkeypatch.setattr(telegram_api, "call", call)
    return fake


def linked(user, telegram_id=555):
    User.objects.filter(pk=user.pk).update(telegram_id=telegram_id)


def placed(buyer, plan):
    return orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 1)])


@pytest.fixture
def queued(buyer, plan, telegram):
    linked(buyer)
    services.enqueue_event("payment_confirmed", 50, placed(buyer, plan).pk)
    return Notification.objects.get(channel="telegram")


def test_a_linked_customer_gets_an_email_row_and_a_telegram_row(
    buyer, plan, operator, telegram, settings
):
    settings.SITE_URL = "https://shop.example.test"
    linked(buyer)
    order = placed(buyer, plan)
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="PRIVATE-BANK"
    )
    email = Notification.objects.get(template_name="payment_confirmed", channel="email")
    row = Notification.objects.get(template_name="payment_confirmed", channel="telegram")
    assert row.dedupe_key == email.dedupe_key.removesuffix(":email") + ":telegram"
    assert (row.chat_id, row.recipient, row.subject, row.html_body) == (555, "", "", "")
    # The product's emoji and a bold title, the state in a quote, the facts as label and value;
    # the order's page is a button the send adds (test_a_telegram_row_is_sent).
    assert row.text_body.startswith(f"<h2>{emoji.OTHER_PRODUCT} {email.subject}</h2>\n")
    assert f"<tr><th>{emoji.STATUS} وضعیت</th><td><mark><b>" in row.text_body
    assert f"<tr><th>{emoji.AMOUNT} مبلغ</th><td><b>" in row.text_body and "تومان" in row.text_body
    framed(row.text_body)
    assert "PRIVATE-BANK" not in row.text_body


def test_an_unlinked_customer_or_a_shop_without_a_bot_gets_email_only(
    buyer, plan, telegram, settings
):
    order = placed(buyer, plan)
    services.enqueue_event("payment_confirmed", 51, order.pk)
    settings.TELEGRAM_BOT_TOKEN = ""
    linked(buyer)
    services.enqueue_event("payment_confirmed", 52, order.pk)
    assert set(Notification.objects.values_list("channel", flat=True)) == {"email"}


def test_a_repeated_occurrence_adds_no_row(buyer, plan, telegram):
    linked(buyer)
    order = placed(buyer, plan)
    for _ in range(2):
        services.enqueue_event("payment_confirmed", 53, order.pk)
    assert sorted(Notification.objects.values_list("channel", flat=True)) == ["email", "telegram"]


def test_the_telegram_text_is_escaped(buyer, plan, telegram, monkeypatch):
    linked(buyer)
    monkeypatch.setattr(services, "render_email", lambda name, context: ("<b>&", "t", "<p>h</p>"))
    services.enqueue_event("payment_confirmed", 54, placed(buyer, plan).pk)
    assert Notification.objects.get(channel="telegram").text_body.startswith(
        f"<h2>{emoji.OTHER_PRODUCT} &lt;b&gt;&amp;</h2>\n"
    )


def test_an_item_update_names_the_product_and_a_delay_its_new_deadline(buyer, plan, telegram):
    linked(buyer)
    plan.product.name = "Netflix Premium"
    plan.product.save(update_fields=["name"])
    order = placed(buyer, plan)
    item = order.items.get()
    due = timezone.now() + timedelta(days=2)
    services.enqueue_event("supply_delayed", 60, order.pk, item_id=item.pk, due_at=due)
    text = Notification.objects.get(channel="telegram").text_body
    assert text.startswith(f"<h2>{emoji.PRODUCTS['netflix']} ")
    assert (
        f"<tr><th>{emoji.PRODUCT} محصول</th><td>\u2068{item.product_snapshot['name']}\u2069، "
        in text
    )
    assert f"<tr><th>{emoji.DEADLINE} زمان تحویل جدید</th><td>تا " in text


def test_delivery_notice_points_to_order_page_without_assuming_email_or_sms(
    buyer, plan, operator, telegram
):
    from apps.orders.tests.test_delivery import deliver, queued

    linked(buyer)
    _, item = queued(buyer, plan, operator)
    deliver(item, operator)
    text = Notification.objects.get(
        template_name="delivery_completed", channel="telegram"
    ).text_body
    framed(text)
    assert "برای دیدن اطلاعات تحویل، صفحه‌ی سفارش را باز کنید و راهنمای آن را بخوانید." in text
    assert "ایمیل" not in text and "پیامک" not in text


@pytest.mark.parametrize(
    "template_name",
    sorted(
        set(Notification.Template.values)
        # The last one speaks of a real transfer: test_returned_transfer frames it.
        - {"purchase_confirmation", "customer_claim", "refund_returned"}
    ),
)
def test_every_notice_keeps_the_frame(buyer, plan, telegram, template_name):
    linked(buyer)
    order = placed(buyer, plan)
    due = timezone.now() + timedelta(days=1)
    services.enqueue_event(template_name, 66, order.pk, item_id=order.items.get().pk, due_at=due)
    framed(Notification.objects.get(channel="telegram").text_body)


def test_catalogue_text_is_escaped_in_the_notice(buyer, plan, telegram):
    # Unescaped, a product named with a tag or an ampersand makes Telegram refuse every
    # notice about it, and a refused notice fails for good.
    linked(buyer)
    plan.product.name = "<b>&"
    plan.product.save(update_fields=["name"])
    order = placed(buyer, plan)
    due = timezone.now() + timedelta(days=1)
    services.enqueue_event("supply_delayed", 64, order.pk, item_id=order.items.get().pk, due_at=due)
    assert (
        "محصول</th><td>\u2068&lt;b&gt;&amp;\u2069، "
        in Notification.objects.get(channel="telegram").text_body
    )


def test_an_update_starts_a_send_at_once(buyer, plan, telegram):
    # The minute run stays the retry; a fresh notice should not wait for it.
    linked(buyer)
    services.enqueue_event("payment_confirmed", 61, placed(buyer, plan).pk)
    assert any("send_order_notifications" in task.name for task in HUEY.pending())


def test_a_refused_send_now_leaves_the_notice_to_the_minute_run(
    buyer, plan, telegram, monkeypatch, caplog
):
    def refused():
        raise ConnectionError("queue unreachable")

    monkeypatch.setattr(notification_tasks, "send_order_notifications", refused)
    linked(buyer)
    with caplog.at_level(logging.WARNING, logger="apps.notifications.services"):
        services.enqueue_event("payment_confirmed", 65, placed(buyer, plan).pk)
    # Both rows are saved for the minute run, with only Telegram immediately due.
    assert Notification.objects.get(channel="telegram").status == "pending"
    assert Notification.objects.get(channel="email").status == "held"
    assert [r.levelname for r in caplog.records if r.name == services.logger.name] == ["WARNING"]


def test_a_telegram_row_is_sent(queued, telegram, settings):
    assert services.send_due_telegram() == 1
    queued.refresh_from_db()
    assert queued.status == "sent" and queued.sent_at is not None
    url = settings.SITE_URL.rstrip("/") + reverse("order-detail", args=[queued.order.order_number])
    # The buttons come from the row's order at send time, so a queued notice needs no new column.
    buttons = [
        [
            {"text": f"{emoji.ORDER} مشاهده‌ی سفارش", "url": url, "style": "primary"},
            {
                "text": f"{emoji.COPY} کپی شماره",
                "copy_text": {"text": str(queued.order.order_number)},
            },
        ]
    ]
    assert telegram.sent == [(555, queued.text_body, buttons)]
    assert telegram.effects == [telegram_api.CONFETTI_EFFECT_ID]
    framed(queued.text_body, buttons)


@pytest.mark.parametrize(
    ("status", "retry_after", "outcome", "least_wait"),
    [
        (429, 900, "pending", 900),
        (403, None, "failed", None),
        (400, None, "failed", None),
        (401, None, "pending", 60),
        (502, None, "pending", 60),
        (None, None, "pending", 60),
    ],
)
def test_telegram_failures_follow_their_rules(
    queued, telegram, status, retry_after, outcome, least_wait
):
    telegram.error = telegram_api.TelegramError(status, retry_after)
    services.send_due_telegram()
    queued.refresh_from_db()
    assert (queued.status, queued.attempts) == (outcome, 1)
    assert queued.last_error_class == f"TelegramError {status or 'network'}"
    if least_wait is None:
        assert queued.next_attempt_at is None
    else:
        assert queued.next_attempt_at >= queued.last_attempt_at + timedelta(seconds=least_wait)


@pytest.mark.parametrize(
    "error, days, mailed, outcome",
    [
        (None, 1, False, "pending"),
        (401, 9, False, "pending"),
        (502, 10, False, "failed"),
        # Its email has told the customer: weeks of old notices at once would tell nothing new.
        (None, 1, True, "failed"),
    ],
)
def test_a_notice_outlasts_an_outage_unless_its_email_went(
    queued, telegram, error, days, mailed, outcome
):
    telegram.error = telegram_api.TelegramError(error)
    since = timezone.now() - timedelta(days=days)
    Notification.objects.filter(pk=queued.pk).update(attempts=5, created_at=since)
    if mailed:
        Notification.objects.filter(channel="email").update(status="sent")
    services.send_due_telegram()
    queued.refresh_from_db()
    assert queued.status == outcome
    if outcome == "pending":
        assert queued.next_attempt_at >= timezone.now() + timedelta(hours=5)
        telegram.error = None
        Notification.objects.filter(pk=queued.pk).update(next_attempt_at=timezone.now())
        assert services.send_due_telegram() == 1


def test_a_notice_whose_answer_was_lost_goes_out_once_more_at_most(queued, telegram):
    telegram.error = telegram_api.TelegramError(None, uncertain=True)
    lost = telegram_api.TelegramError(502, uncertain=True)
    with travel(timezone.now(), tick=False) as clock:
        for out_of_reach, hours, status, sent in [
            (None, 0, "pending", 1),
            # A relay that answers for a Telegram it cannot reach does not cost the one more.
            (lost, 1, "pending", 1),
            (None, 6, "failed", 2),
            (None, 24, "failed", 2),
        ]:
            telegram.out_of_reach = out_of_reach
            clock.shift(timedelta(hours=hours))
            assert services.send_due_telegram() == 0
            queued.refresh_from_db()
            assert (queued.status, len(telegram.sent)) == (status, sent)


@pytest.mark.parametrize("now_linked_to", [None, 777])
def test_a_changed_link_receives_nothing(queued, telegram, buyer, now_linked_to):
    linked(buyer, now_linked_to)
    services.send_due_telegram()
    queued.refresh_from_db()
    assert (queued.status, queued.last_error_class) == ("failed", "binding_changed")
    assert telegram.sent == []


def test_without_a_token_nothing_is_sent(queued, telegram, settings):
    settings.TELEGRAM_BOT_TOKEN = ""
    assert services.send_due_telegram() == 0
    queued.refresh_from_db()
    assert (queued.status, queued.attempts, telegram.sent) == ("pending", 0, [])


def test_an_unlink_waits_for_a_send_in_progress(queued, buyer, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow_send(chat_id, text, **kwargs):
        started.set()
        release.wait(10)
        return {"message_id": 1}

    monkeypatch.setattr(telegram_api, "send_message", slow_send)
    sender = threading.Thread(
        target=in_connection, args=(queue.Queue(), services.send_due_telegram)
    )
    sender.start()
    try:
        assert started.wait(10)
        # The send holds the customer's row: changing the link must wait, not slip in.
        with pytest.raises(OperationalError), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '300ms'")
            User.objects.filter(pk=buyer.pk).update(telegram_id=None)
    finally:
        release.set()
        sender.join(10)
    queued.refresh_from_db()
    assert queued.status == "sent"


def test_the_email_quota_wait_leaves_telegram_alone(queued, telegram, monkeypatch):
    def full(*args, **kwargs):
        raise MailQuotaExceeded

    monkeypatch.setattr(services, "send_templated_email", full)
    services.discover_confirmations()
    services.send_due_notifications()
    email = Notification.objects.get(template_name="purchase_confirmation")
    assert email.next_attempt_at > timezone.now() + timedelta(minutes=14)
    queued.refresh_from_db()
    assert queued.next_attempt_at <= timezone.now()
    ConfirmationSweep.objects.filter(pk=1).update(
        quota_wait_until=timezone.now() + timedelta(minutes=15)
    )
    send_order_notifications.call_local()
    queued.refresh_from_db()
    assert queued.status == "sent"
    email.refresh_from_db()
    assert email.status == "pending"
    assert (
        Notification.objects.get(template_name=queued.template_name, channel="email").status
        == "skipped"
    )


def test_a_slow_mail_server_does_not_keep_the_telegram_notices_waiting(
    queued, telegram, monkeypatch
):
    sent_before_mail = []

    def slow(*args, **kwargs):
        sent_before_mail.append(len(telegram.sent))
        raise TimeoutError("timed out")

    monkeypatch.setattr(services, "send_templated_email", slow)
    send_order_notifications.call_local()
    assert sent_before_mail == [1]


@pytest.mark.parametrize("status, tried", [(None, 1), (502, 2)])
def test_a_telegram_out_of_reach_ends_the_run_and_costs_the_others_no_attempt(
    queued, telegram, status, tried
):
    # The mail goes after Telegram, so it must not wait out every notice's timeout.
    services.enqueue_event("payment_confirmed", 51, queued.order_id)
    telegram.error = telegram_api.TelegramError(status)
    assert services.send_due_telegram() == 0
    notices = Notification.objects.filter(channel="telegram").order_by("pk")
    assert list(notices.values_list("attempts", flat=True)) == [1] * tried + [0] * (2 - tried)
    telegram.error = None
    assert services.send_due_telegram() == 2 - tried
