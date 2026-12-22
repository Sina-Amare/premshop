import re
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.core.email_log import fingerprint
from apps.core.formatting import format_jalali
from apps.core.models import MailAttempt
from apps.notifications.models import Notification
from apps.orders.models import Order

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator(client):
    user = get_user_model().objects.create_superuser("panel@example.test")
    client.force_login(user)
    return user


def gregorian_months(body: str) -> list[str]:
    names = ("نوامبر", "دسامبر", "ژانویه", "November", "December", "January")
    return [name for name in names if name in body]


def test_an_order_messages_page_reads_in_the_panels_own_terms(client, operator):
    order = Order.objects.create(user=operator, subtotal=0, total_amount=0)
    message = Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:placed:email",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.EMAIL,
        recipient="buyer@example.test",
        next_attempt_at=timezone.now(),
    )
    url = reverse("admin:notifications_notification_change", args=[message.pk])
    body = client.get(url).content.decode()
    assert format_jalali(message.created_at) in body
    assert not gregorian_months(body)
    assert "dedupe key" not in body.lower() and "کلید یکتای پیام" not in body


def test_a_message_page_shows_its_text_and_only_its_channels_fields(client, operator):
    order = Order.objects.create(user=operator, subtotal=0, total_amount=0)
    telegram = Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:placed:telegram",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.TELEGRAM,
        chat_id=424242,
        text_body="<b>سفارش ثبت شد</b>\nخط دوم",
        next_attempt_at=timezone.now(),
    )
    url = reverse("admin:notifications_notification_change", args=[telegram.pk])
    body = client.get(url).content.decode()
    assert "<b>سفارش ثبت شد</b>" not in body and "&lt;b&gt;" not in body
    assert "سفارش ثبت شد<br>خط دوم" in body
    assert "424242" in body
    assert "کد پاسخ SMTP" not in body and "نسخه‌ی HTML" not in body
    email = Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:placed:email",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.EMAIL,
        recipient="buyer@example.test",
        next_attempt_at=timezone.now(),
    )
    url = reverse("admin:notifications_notification_change", args=[email.pk])
    body = client.get(url).content.decode()
    assert "گفت‌وگوی تلگرام" not in body and "buyer@example.test" in body


def test_a_message_text_with_markup_in_it_is_shown_as_text(client, operator):
    order = Order.objects.create(user=operator, subtotal=0, total_amount=0)
    row = Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:hostile:telegram",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.TELEGRAM,
        chat_id=1,
        text_body="a < b & <img src=x onerror=alert(1)> &lt;script&gt;",
        next_attempt_at=timezone.now(),
    )
    url = reverse("admin:notifications_notification_change", args=[row.pk])
    body = client.get(url).content.decode()
    assert "onerror" not in body and "<img src=x" not in body
    assert "a &lt; b &amp;" in body and "&amp;lt;script&amp;gt;" in body


def test_a_mail_attempts_page_dates_its_moments_in_jalali(client, operator):
    attempt = MailAttempt.objects.create(
        template="password_reset",
        recipient_hash=fingerprint("buyer@example.test"),
        status=MailAttempt.Status.ACCEPTED,
        completed_at=timezone.now(),
    )
    url = reverse("admin:core_mailattempt_change", args=[attempt.pk])
    body = client.get(url).content.decode()
    assert format_jalali(attempt.created_at) in body
    assert not gregorian_months(body)


def test_the_order_message_list_counts_in_persian_digits(client, operator):
    order = Order.objects.create(user=operator, subtotal=0, total_amount=0)
    Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:list:email",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.EMAIL,
        recipient="buyer@example.test",
        next_attempt_at=timezone.now(),
    )
    body = client.get(reverse("admin:notifications_notification_changelist")).content.decode()
    assert re.search(r"field-attempts_shown[^>]*>\s*۰\s*<", body)


def test_a_message_page_prints_its_counts_and_codes_in_persian_digits(client, operator):
    order = Order.objects.create(user=operator, subtotal=0, total_amount=0)
    row = Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:detail:telegram",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.TELEGRAM,
        chat_id=987654321,
        attempts=3,
        next_attempt_at=timezone.now(),
    )
    url = reverse("admin:notifications_notification_change", args=[row.pk])
    body = client.get(url).content.decode()
    assert "۳" in body and not re.search(r">\s*3\s*<", body)
    # A chat id is a code to copy, not a count to read: it stays as Telegram writes it.
    assert "987654321" in body
    # An SMTP code belongs to an email, and reads in Persian digits there.
    mail = Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:detail:email",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.EMAIL,
        recipient="buyer@example.test",
        smtp_code=550,
        next_attempt_at=timezone.now(),
    )
    url = reverse("admin:notifications_notification_change", args=[mail.pk])
    body = client.get(url).content.decode()
    assert "۵۵۰" in body and not re.search(r">\s*550\s*<", body)


def test_a_message_page_never_prints_the_mail_source_or_an_unused_recipient(client, operator):
    order = Order.objects.create(user=operator, subtotal=0, total_amount=0)
    mail = Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:source:email",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.EMAIL,
        recipient="buyer@example.test",
        html_body="<!doctype html><table><tr><td>سفارش ثبت شد</td></tr></table>",
        text_body="سفارش ثبت شد",
        next_attempt_at=timezone.now(),
    )
    body = client.get(reverse("admin:notifications_notification_change", args=[mail.pk]))
    text = body.content.decode()
    assert "&lt;table" not in text and "نسخه‌ی HTML" not in text
    assert "سفارش ثبت شد" in text and "buyer@example.test" in text
    telegram = Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:source:telegram",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.TELEGRAM,
        chat_id=5,
        next_attempt_at=timezone.now(),
    )
    url = reverse("admin:notifications_notification_change", args=[telegram.pk])
    assert "گیرنده" not in client.get(url).content.decode()


def test_the_list_keeps_the_next_attempt_time_on_one_line(client, operator):
    order = Order.objects.create(user=operator, subtotal=0, total_amount=0)
    Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:next:email",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.EMAIL,
        recipient="buyer@example.test",
        next_attempt_at=timezone.now(),
    )
    body = client.get(reverse("admin:notifications_notification_changelist")).content.decode()
    assert re.search(r'field-next_send[^>]*>\s*<span class="panel-date">', body)


def test_the_list_costs_the_same_however_many_messages_wait(
    client, operator, django_assert_num_queries
):
    """Each waiting email asked for the quota's wait again, one query a row."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.core.formatting import panel_moment
    from apps.notifications.models import ConfirmationSweep

    wait = timezone.now() + timedelta(hours=5)
    ConfirmationSweep.objects.update_or_create(pk=1, defaults={"quota_wait_until": wait})
    url = reverse("admin:notifications_notification_changelist")

    def add(count: int) -> None:
        for _ in range(count):
            order = Order.objects.create(user=operator, subtotal=0, total_amount=0)
            Notification.objects.create(
                order=order,
                dedupe_key=f"order:{order.pk}:wait:email",
                template_name=Notification.Template.values[0],
                channel=Notification.Channel.EMAIL,
                recipient="buyer@example.test",
                next_attempt_at=timezone.now(),
            )

    add(2)
    client.get(url)
    with CaptureQueriesContext(connection) as few:
        body = client.get(url).content.decode()
    # The quota holds the email back, so the later of the two times is the true one.
    assert body.count(panel_moment(wait)) == 2
    add(6)
    with django_assert_num_queries(len(few)):
        client.get(url)


def test_what_went_wrong_is_one_column_and_an_empty_cell_is_marked(client, operator):
    order = Order.objects.create(user=operator, subtotal=0, total_amount=0)
    row = Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:error:email",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.EMAIL,
        recipient="buyer@example.test",
        next_attempt_at=timezone.now(),
    )
    url = reverse("admin:notifications_notification_changelist")
    empty = re.compile(r'field-error_shown[^>]*>\s*<span class="is-nothing">—</span>')
    assert empty.search(client.get(url).content.decode())
    Notification.objects.filter(pk=row.pk).update(
        status="failed", next_attempt_at=None, last_error_class="SMTPDataError", smtp_code=550
    )
    cell = client.get(url).content.decode().split("field-error_shown", 1)[1].split("</td>", 1)[0]
    assert "<bdi>SMTPDataError</bdi>" in cell and "<bdi>۵۵۰</bdi>" in cell


def test_a_mail_attempt_is_named_with_a_persian_number(client, operator):
    from apps.core.formatting import to_persian_digits

    attempt = MailAttempt.objects.create(
        template="password_reset",
        recipient_hash=fingerprint("buyer@example.test"),
        status=MailAttempt.Status.ACCEPTED,
        completed_at=timezone.now(),
    )
    assert str(attempt).endswith(f" {to_persian_digits(attempt.pk)}")
    url = reverse("admin:core_mailattempt_change", args=[attempt.pk])
    assert str(attempt) in client.get(url).content.decode()
