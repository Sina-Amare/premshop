import re
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from apps.core.email_log import fingerprint
from apps.core.formatting import format_jalali, panel_moment, to_persian_digits
from apps.core.models import MailAttempt
from apps.notifications.models import MAYBE_SENT, ConfirmationSweep, Notification
from apps.orders.models import Order

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator(client):
    user = get_user_model().objects.create_superuser("panel@example.test")
    client.force_login(user)
    return user


def message_for(user, key: str, **values) -> Notification:
    """An email about an order of its own, waiting unless told otherwise."""
    order = Order.objects.create(user=user, subtotal=0, total_amount=0)
    values = {"next_attempt_at": timezone.now(), "recipient": "buyer@example.test", **values}
    return Notification.objects.create(
        order=order,
        dedupe_key=f"order:{order.pk}:{key}",
        template_name=Notification.Template.values[0],
        channel=Notification.Channel.EMAIL,
        **values,
    )


def list_rows(client) -> list[str]:
    """What each row of the message list says, without its markup."""
    body = client.get(reverse("admin:notifications_notification_changelist")).content.decode()
    table = body.split('id="result_list"', 1)[1].split("</table>", 1)[0].split("</thead>", 1)[1]
    return [" ".join(strip_tags(row).split()) for row in table.split("</tr>") if "<td" in row]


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


def test_the_list_starts_with_the_newest_message_and_says_when_each_was_made(client, operator):
    """The oldest came first, beside a count of attempts that told nobody anything."""
    now = timezone.now()
    old = message_for(operator, "old", created_at=now - timedelta(days=3), next_attempt_at=None)
    new = message_for(operator, "new", created_at=now - timedelta(hours=1), next_attempt_at=None)
    rows = list_rows(client)
    for row, message in zip(rows, (new, old), strict=True):
        assert f"سفارش {to_persian_digits(message.order.order_number)}" in row
        assert panel_moment(message.created_at) in row
        assert not re.search("[0-9]", row)


def test_a_message_well_past_its_time_is_marked_late(client, operator):
    """Five minutes are the program's own rhythm; an email that waits for quota is not late."""
    now = timezone.now()
    late = message_for(operator, "late", next_attempt_at=now - timedelta(minutes=6))
    assert "دیر شده" in list_rows(client)[0]
    Notification.objects.filter(pk=late.pk).update(next_attempt_at=now - timedelta(minutes=4))
    assert "دیر شده" not in list_rows(client)[0]
    Notification.objects.filter(pk=late.pk).update(next_attempt_at=now - timedelta(minutes=6))
    wait = {"quota_wait_until": now + timedelta(hours=5)}
    ConfirmationSweep.objects.update_or_create(pk=1, defaults=wait)
    assert "دیر شده" not in list_rows(client)[0]


def test_an_address_in_a_message_keeps_its_own_order_and_the_rest_stays_text(client, operator):
    text = "جزئیات سفارش:\nhttps://premshop.ir/account/orders/1002/\n۵ < ۶ & @premshop_support"
    message = message_for(operator, "text", text_body=text)
    page = reverse("admin:notifications_notification_change", args=[message.pk])
    body = client.get(page).content.decode()
    address = "<bdi>https://premshop.ir/account/orders/1002/</bdi>"
    assert f"جزئیات سفارش:<br>{address}<br>۵ &lt; ۶ &amp; <bdi>@premshop_support</bdi>" in body


def test_a_message_leads_to_its_order_only_for_who_may_see_orders(client, operator):
    message = message_for(operator, "link")
    page = reverse("admin:notifications_notification_change", args=[message.pk])
    order = reverse("admin:orders_order_change", args=[message.order_id])
    assert order in client.get(page).content.decode()
    staff = get_user_model().objects.create_user("reader@example.test", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_notification"))
    client.force_login(staff)
    body = client.get(page).content.decode()
    assert f"سفارش {to_persian_digits(message.order.order_number)}" in body
    assert order not in body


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


def test_what_went_wrong_is_a_sentence_and_its_code_stays_on_the_messages_page(client, operator):
    failed = {"status": "failed", "next_attempt_at": None, "smtp_code": 550}
    message = message_for(operator, "error", last_error_class="SMTPDataError", **failed)
    [row] = list_rows(client)
    reason = "سرویس ایمیل پیام را نپذیرفت."
    assert "ناموفق" in row and reason in row
    assert "SMTPDataError" not in row and "۵۵۰" not in row
    page = reverse("admin:notifications_notification_change", args=[message.pk])
    body = client.get(page).content.decode()
    assert reason in body and "SMTPDataError" in body and "۵۵۰" in body


def test_a_message_that_may_have_arrived_is_not_called_lost(client, operator):
    message = message_for(
        operator,
        "error",
        status="failed",
        next_attempt_at=None,
        last_error_class=f"SMTPServerDisconnected{MAYBE_SENT}",
    )
    page = reverse("admin:notifications_notification_change", args=[message.pk])
    body = client.get(page).content.decode()
    assert "معلوم نیست پیام رسیده باشد" in body
    assert "این ایمیل به مشتری نرسید" not in body and "برقرار نشد" not in body


def test_a_mail_attempt_is_named_with_a_persian_number(client, operator):
    attempt = MailAttempt.objects.create(
        template="password_reset",
        recipient_hash=fingerprint("buyer@example.test"),
        status=MailAttempt.Status.ACCEPTED,
        completed_at=timezone.now(),
    )
    assert str(attempt).endswith(f" {to_persian_digits(attempt.pk)}")
    url = reverse("admin:core_mailattempt_change", args=[attempt.pk])
    assert str(attempt) in client.get(url).content.decode()
