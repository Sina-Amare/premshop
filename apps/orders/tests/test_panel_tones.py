import re
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.core.email_log import fingerprint
from apps.core.models import MailAttempt
from apps.notifications.models import Notification
from apps.orders import status as order_status
from apps.orders.models import OrderItem
from apps.orders.services import OrderLine
from apps.orders.tests.test_delivery import deliver
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_order_detail import order_for_state
from apps.orders.tests.test_paid_cancellation import paid_order
from apps.orders.tests.test_replacement import claim

pytestmark = pytest.mark.django_db(transaction=True)


def queue(client, operator, tab="all"):
    client.force_login(operator)
    url = reverse("admin:orders_order_changelist")
    return client.get(url, {"tab": tab}).content.decode()


def row_control(body):
    """The one control at the end of the first row, by its word: a button where work waits, a
    quiet link where none does."""
    kind, word = re.search(
        r'<a class="[^"]*(order-row-action|order-row-view)[^"]*"[^>]*>(?:<[^>]+>)*([^<]+)', body
    ).groups()
    return kind, word.strip()


# A pill shows the operator's own word for the item, so its colour follows that word. Of an item
# cancelled with a refund owed the list says what waits, in amber, and its sum beside it.
@pytest.mark.parametrize(
    "state, tone, kind, word",
    [
        ("queued", "progress", "order-row-action", "تحویل"),
        ("unpaid", "attention", "order-row-action", "پیگیری پرداخت"),
        ("waiting", "attention", "order-row-action", "پیگیری اطلاعات"),
        ("claimed", "progress", "order-row-action", "رسیدگی به تعویض"),
        ("owed", "attention", "order-row-action", "ثبت واریز"),
        ("delivered", "done", "order-row-view", "مشاهده"),
        ("cancelled", "problem", "order-row-view", "مشاهده"),
        ("overdue", "closed", "order-row-view", "مشاهده"),
    ],
)
def test_the_queue_gives_each_item_its_tone_and_each_order_its_next_step(
    client, buyer, plan, operator, state, tone, kind, word
):
    order = order_for_state(buyer, plan, operator, state)
    item = order.items.get()
    body = queue(client, operator)
    said = "بازپرداخت در انتظار واریز" if state == "owed" else item.get_status_display()
    pill = f'data-tone="{tone}" data-state="{item.status}">{said}</span>'
    # Once per row: the state was a pill and a second sentence under it.
    assert body.count(f'<span class="order-status" {pill}') == 1
    assert row_control(body) == (kind, word)
    if state == "owed":
        assert '<span class="order-queue-needs"><span>۲۰۰,۰۰۰ تومان</span>' in body


def test_a_late_item_is_a_problem_and_the_first_thing_to_do(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "queued")
    order.items.update(due_at=timezone.now() - timedelta(minutes=5))
    body = queue(client, operator)
    assert 'data-tone="problem" data-state="QUEUED">دیر شده</span>' in body
    assert 'data-clock="overdue">۵ دقیقه از مهلت گذشته</span>' in body
    assert row_control(body) == ("order-row-action", "تحویل")


def test_a_tab_shows_its_own_items_and_its_button_is_about_them(client, buyer, plan, operator):
    order_for_state(buyer, plan, operator, "mixed")  # one unit awaits details, one is queued
    body = queue(client, operator, "waiting")
    assert f'data-state="{OrderItem.Status.QUEUED.value}"' not in body
    assert "همراه با ۱ محصول دیگر (" in body
    # It said «تحویل», of a product the row does not show.
    assert row_control(body) == ("order-row-action", "پیگیری اطلاعات")
    assert row_control(queue(client, operator)) == ("order-row-action", "تحویل")


def test_the_claims_tab_does_its_own_errand_and_names_the_late_item(client, buyer, plan, operator):
    """The row answers the claim it is listed for; the order's page still starts with the delay."""
    _, items = paid_order(buyer, operator, [OrderLine(plan, 2)])
    deliver(items[0], operator)
    claim(items[0], operator)
    OrderItem.objects.filter(pk=items[1].pk).update(due_at=timezone.now() - timedelta(minutes=5))
    body = queue(client, operator, "claims")
    assert f'data-state="{OrderItem.Status.QUEUED.value}"' not in body
    assert '<span data-tone="problem">دیر شده</span>' in body
    assert row_control(body) == ("order-row-action", "رسیدگی به تعویض")
    assert row_control(queue(client, operator)) == ("order-row-action", "تحویل")


def test_the_order_page_shows_each_items_status_in_its_tone(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "owed")
    client.force_login(operator)
    body = client.get(reverse("admin:orders_order_change", args=[order.pk])).content.decode()
    # What waits leads, and behind it that the purchase is cancelled, which is red with its cross,
    # here as on the customer's page (owner, 2026-11-11).
    waits = body.index('data-tone="attention" data-state="CANCELLED">بازپرداخت در انتظار واریز<')
    cancelled = '<span class="order-status" data-tone="problem" data-state="CANCELLED">لغوشده<'
    assert waits < body.index(cancelled)
    assert "واریز بازپرداخت ۲۰۰,۰۰۰ تومان" in body and "ثبت واریز بازپرداخت</button>" in body
    # The payment's history reads in its tone, and each move in the order's history carries
    # the tone of the status it reached.
    assert '<span class="order-status" data-tone="done">تأییدشده</span>' in body
    moves = body.split('class="order-moments"', 1)[1]
    assert re.search(r'<li data-tone="problem">\s*<p[^>]*><strong>لغو شد</strong>', moves)


def test_a_sent_refund_reads_as_done_beside_the_payment(client, buyer, plan, operator):
    """A cross beside money read as «not paid»."""
    order = order_for_state(buyer, plan, operator, "refunded")
    client.force_login(operator)
    body = client.get(reverse("admin:orders_order_change", args=[order.pk])).content.decode()
    assert '<span class="order-status" data-tone="done">واریزشده</span>' in body


def test_unfold_labels_draw_the_shared_pill_in_its_tone(client, plan, operator):
    client.force_login(operator)
    body = client.get(reverse("admin:catalog_product_changelist")).content.decode()
    assert '<span class="panel-pill" data-tone="done">' in body
    assert "text-[11px] uppercase" not in body


@pytest.mark.parametrize(
    "value, tone",
    [
        (Notification.Status.PENDING, "progress"),
        (Notification.Status.SENT, "done"),
        (Notification.Status.FAILED, "problem"),
    ],
)
def test_each_order_message_status_reads_in_its_tone(client, buyer, plan, operator, value, tone):
    order_for_state(buyer, plan, operator, "queued")  # confirming payment queues its notice
    assert Notification.objects.exists()
    Notification.objects.update(status=value)
    client.force_login(operator)
    body = client.get(reverse("admin:notifications_notification_changelist")).content.decode()
    assert f'<span class="panel-pill" data-tone="{tone}">' in body


@pytest.mark.parametrize(
    "value, tone",
    [
        (MailAttempt.Status.IN_FLIGHT, "progress"),
        (MailAttempt.Status.ACCEPTED, "done"),
        (MailAttempt.Status.REJECTED, "problem"),
        (MailAttempt.Status.UNCERTAIN, "problem"),
        (MailAttempt.Status.BLOCKED, "problem"),
    ],
)
def test_each_mail_attempt_reads_in_its_tone(client, operator, value, tone):
    """Amber is the customer's move or a clock: a send nobody can confirm is a problem."""
    MailAttempt.objects.create(
        template="password_reset", recipient_hash=fingerprint("buyer@example.test"), status=value
    )
    client.force_login(operator)
    body = client.get(reverse("admin:core_mailattempt_changelist")).content.decode()
    assert f'<span class="panel-pill" data-tone="{tone}">{value.label}</span>' in body


@pytest.mark.parametrize(
    "states, first",
    [
        (["unpaid", "queued"], "queued"),
        (["awaiting_input", "late"], "late"),
        (["queued", "late"], "late"),
        (["replacement", "queued"], "replacement"),
        (["refund_owed", "replacement"], "replacement"),
        (["awaiting_input", "refund_owed"], "refund_owed"),
        (["delivered", "cancelled"], None),
        (["expired", "cancelled"], None),
    ],
)
def test_the_operators_next_step_puts_their_own_moves_first(states, first):
    assert order_status.operator_next(states) == first
