"""Unified messaging status page: sections, permissions, period filters, and refresh cooldown."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from time_machine import travel

from apps.accounts.models import User
from apps.core import mail_cycle, ratelimit, sms_log, sms_status
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.models import MailAttempt, MailCycleReading, SmsAttempt, SmsCreditReading
from apps.notifications.models import Notification
from apps.orders.tests.conftest import buyer as buyer
from apps.orders.tests.conftest import plan as plan
from apps.orders.tests.test_queue_admin import make_order

NOW = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
pytestmark = pytest.mark.django_db


def staff_with(client, phone: str, *codenames: str) -> User:
    user = User.objects.create_user(phone=phone, is_staff=True)
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    client.force_login(user, backend=PASSWORD_BACKEND)
    return user


def test_messaging_status_enforces_per_section_permissions(client):
    url = reverse("admin:notifications_messaging_status")

    staff_with(client, "09120000101")
    assert client.get(url).status_code == 403

    staff_with(client, "09120000102", "view_mailattempt")
    mail_only = client.get(url)
    assert mail_only.status_code == 200
    body = mail_only.content.decode()
    assert 'data-section="email"' in body
    assert 'data-section="sms"' not in body
    assert 'data-section="notifications"' not in body

    staff_with(client, "09120000103", "view_smsattempt")
    sms_only = client.get(url)
    assert sms_only.status_code == 200
    body = sms_only.content.decode()
    assert 'data-section="sms"' in body
    assert 'data-section="email"' not in body
    assert 'data-section="notifications"' not in body

    staff_with(client, "09120000104", "view_notification")
    notif_only = client.get(url)
    assert notif_only.status_code == 200
    body = notif_only.content.decode()
    assert 'data-section="notifications"' in body
    assert 'data-section="email"' not in body
    assert 'data-section="sms"' not in body


@pytest.mark.django_db(transaction=True)
def test_messaging_status_reports_accurate_counts_remaining_and_periods(
    client, settings, buyer, plan
):
    settings.SMTP2GO_API_KEY = "test-smtp-key"  # noqa: S105
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-02"
    settings.EMAIL_QUOTA_STARTING_USAGE = 5
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    owner = User.objects.create_superuser("status-owner@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)

    with travel(NOW, tick=False):
        MailCycleReading.objects.create(
            started_at=NOW,
            read_at=NOW,
            cycle_start=datetime(2026, 12, 2, tzinfo=UTC),
            used=8,
            allowance=1000,
            local_used=8,
            outcome=MailCycleReading.Outcome.READ,
        )
        SmsCreditReading.objects.create(
            started_at=NOW,
            read_at=NOW,
            credit=Decimal("385.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW,
            archive_outcome=SmsCreditReading.Outcome.READ,
            archive_synced_at=NOW,
            archive_attempted_at=NOW,
        )
        # 2 recent emails (today) + 1 older email (10 days ago)
        MailAttempt.objects.create(
            template="payment_confirmed",
            recipient_hash="a" * 64,
            status=MailAttempt.Status.ACCEPTED,
            smtp_code=250,
            created_at=NOW - timedelta(hours=1),
        )
        MailAttempt.objects.create(
            template="delivery_code",
            recipient_hash="b" * 64,
            status=MailAttempt.Status.REJECTED,
            smtp_code=550,
            created_at=NOW - timedelta(hours=2),
        )
        MailAttempt.objects.create(
            template="otp_code",
            recipient_hash="c" * 64,
            status=MailAttempt.Status.ACCEPTED,
            smtp_code=250,
            created_at=NOW - timedelta(days=10),
        )

        # 2 SMS attempts (1 today delivered, 1 ten days ago blacklisted)
        ratelimit.hit(ratelimit.SMS_DAILY_BUDGET, "shop")
        SmsAttempt.objects.create(
            kind=SmsAttempt.Kind.LOGIN_CODE,
            mode=SmsAttempt.Mode.BULK,
            recipient_hash=sms_log.phone_fingerprint("09123456789"),
            status=SmsAttempt.Status.ACCEPTED,
            delivery_state=SmsAttempt.DeliveryState.DELIVERED,
            http_status=200,
            provider_status=1,
            message_id=1001,
            cost=Decimal("1.00"),
            created_at=NOW - timedelta(hours=1),
        )
        SmsAttempt.objects.create(
            kind=SmsAttempt.Kind.PROVIDER_SYNC,
            mode=SmsAttempt.Mode.UNKNOWN,
            recipient_hash=sms_log.phone_fingerprint("09120001122"),
            status=SmsAttempt.Status.ACCEPTED,
            delivery_state=SmsAttempt.DeliveryState.BLACKLISTED,
            http_status=200,
            provider_status=1,
            message_id=1002,
            cost=Decimal("2.00"),
            created_at=NOW - timedelta(days=10),
        )

        order = make_order(buyer, plan, "QUEUED")
        Notification.objects.create(
            order=order,
            dedupe_key="ms-tg-1",
            template_name=Notification.Template.PAYMENT,
            channel=Notification.Channel.TELEGRAM,
            recipient="buyer@example.test",
            chat_id=12345,
            subject="s",
            text_body="t",
            html_body="h",
            status=Notification.Status.SENT,
            sent_at=NOW - timedelta(hours=1),
            created_at=NOW - timedelta(hours=1),
        )
        Notification.objects.create(
            order=order,
            dedupe_key="ms-em-1",
            template_name=Notification.Template.PAYMENT,
            channel=Notification.Channel.EMAIL,
            recipient="buyer@example.test",
            subject="s",
            text_body="t",
            html_body="h",
            status=Notification.Status.FAILED,
            created_at=NOW - timedelta(hours=1),
        )

        url = reverse("admin:notifications_messaging_status")
        resp_30 = client.get(url)
        assert resp_30.status_code == 200
        email_ctx = resp_30.context["email_section"]
        sms_ctx = resp_30.context["sms_section"]
        notif_ctx = resp_30.context["notifications_section"]

        assert email_ctx["period_counts"]["total"] == 3
        assert email_ctx["period_counts"]["accepted"] == 2
        assert email_ctx["period_counts"]["problem"] == 1
        assert email_ctx["provider_remaining"] == 992
        assert email_ctx["shop_monthly_remaining"] == 1000 - email_ctx["quota"]["monthly"]

        assert sms_ctx["health_tone"] == "done"
        assert sms_ctx["quota"]["credit"] == Decimal("385.00")
        assert sms_ctx["quota"]["daily_used"] == 1
        assert sms_ctx["quota"]["daily_remaining"] == 299
        assert sms_ctx["period_counts"]["total"] == 2
        assert sms_ctx["period_counts"]["delivered"] == 1
        assert sms_ctx["period_counts"]["blacklisted"] == 1
        assert sms_ctx["period_counts"]["cost_total"] == Decimal("3.00")

        assert notif_ctx["counts"]["telegram_sent"] == 1
        assert notif_ctx["counts"]["failed"] == 1

        # Today period narrows both email and SMS reports to today's rows only.
        resp_today = client.get(url, {"period": "today"})
        assert resp_today.status_code == 200
        assert resp_today.context["email_section"]["period_counts"]["total"] == 2
        assert resp_today.context["sms_section"]["period_counts"]["total"] == 1

        # Unknown period falls back safely to default ("30").
        assert client.get(url, {"period": "bogus"}).context["period"] == "30"


def test_manual_refresh_polls_only_permitted_providers_and_enforces_cooldown(
    client, settings, monkeypatch
):
    settings.SMTP2GO_API_KEY = "test-smtp-key"  # noqa: S105
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    mail_calls: list[bool] = []
    sms_calls: list[bool] = []
    monkeypatch.setattr(mail_cycle, "poll", lambda: mail_calls.append(True) or True)
    monkeypatch.setattr(sms_status, "poll", lambda: sms_calls.append(True) or True)

    url = reverse("admin:notifications_messaging_status")

    # Notifications-only user has no upstream provider to poll and must not consume cooldowns.
    staff_with(client, "09120000104", "view_notification")
    with travel(NOW, tick=False):
        notif_resp = client.post(url, follow=True)
        assert notif_resp.status_code == 200
        assert mail_calls == [] and sms_calls == []

    # SMS-only user sees failure reported accurately when SMS poll returns False,
    # and only consumes the SMS cooldown (not email's).
    monkeypatch.setattr(sms_status, "poll", lambda: sms_calls.append(False) or False)
    staff_with(client, "09120000105", "view_smsattempt")
    with travel(NOW, tick=False):
        failed_resp = client.post(url, {"period": "7"}, follow=True)
        assert failed_resp.redirect_chain[-1][0] == f"{url}?period=7"
        assert "به‌روزرسانی شد" not in failed_resp.content.decode()
        assert "ناموفق بود" in failed_resp.content.decode()
        assert sms_calls == [False]

        # Immediate second SMS refresh hits SMS cooldown.
        client.post(url, {"period": "7"})
        assert sms_calls == [False]

    # Email-only user is NOT blocked by SMS's cooldown.
    staff_with(client, "09120000106", "view_mailattempt")
    with travel(NOW, tick=False):
        email_resp = client.post(url, follow=True)
        assert mail_calls == [True]
        assert "به‌روزرسانی شد" in email_resp.content.decode()

    # After cooldown, a failure in one provider does not skip the other, and partial
    # success is reported as partial rather than full success.
    owner = User.objects.create_superuser("refresh-owner@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    monkeypatch.setattr(
        mail_cycle, "poll", lambda: (_ for _ in ()).throw(RuntimeError("smtp db write error"))
    )
    monkeypatch.setattr(sms_status, "poll", lambda: sms_calls.append(True) or True)
    with travel(NOW + timedelta(seconds=61), tick=False):
        partial = client.post(url, follow=True)
        assert sms_calls == [False, True]
        body = partial.content.decode()
        assert "فقط بخشی از سرویس‌های ارسال به‌روزرسانی شد" in body


def test_today_counts_order_messages_queued_before_tehran_midnight_and_sent_after(
    client, buyer, plan
):
    from zoneinfo import ZoneInfo

    tehran = ZoneInfo("Asia/Tehran")
    after_midnight = datetime(2026, 12, 14, 0, 5, tzinfo=tehran)
    before_midnight = datetime(2026, 12, 13, 23, 58, tzinfo=tehran)
    sent_after = datetime(2026, 12, 14, 0, 2, tzinfo=tehran)

    owner = User.objects.create_superuser("midnight-owner@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    order = make_order(buyer, plan, "QUEUED")
    Notification.objects.create(
        order=order,
        dedupe_key="ms-midnight-tg",
        template_name=Notification.Template.PAYMENT,
        channel=Notification.Channel.TELEGRAM,
        recipient="buyer@example.test",
        chat_id=98765,
        subject="s",
        text_body="t",
        html_body="h",
        status=Notification.Status.SENT,
        created_at=before_midnight,
        sent_at=sent_after,
    )

    Notification.objects.create(
        order=order,
        dedupe_key="ms-midnight-em",
        template_name=Notification.Template.PAYMENT,
        channel=Notification.Channel.EMAIL,
        recipient="buyer@example.test",
        subject="s",
        text_body="t",
        html_body="h",
        status=Notification.Status.SENT,
        created_at=before_midnight,
        sent_at=sent_after,
    )

    with travel(after_midnight, tick=False):
        resp = client.get(reverse("admin:notifications_messaging_status"), {"period": "today"})
    assert resp.status_code == 200
    assert resp.context["notifications_section"]["counts"]["telegram_sent"] == 1
    assert resp.context["notifications_section"]["counts"]["email_sent"] == 1


def test_sms_section_separates_uncertain_labels_acceptance_window_and_report_error(
    client, settings
):
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    owner = User.objects.create_superuser("honest-owner@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    with travel(NOW, tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW,
            read_at=NOW,
            credit=Decimal("385.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.FAILED,
            live_synced_at=None,
        )
        SmsAttempt.objects.create(
            kind=SmsAttempt.Kind.LOGIN_CODE,
            mode=SmsAttempt.Mode.BULK,
            status=SmsAttempt.Status.ACCEPTED,
            created_at=NOW,
        )
        SmsAttempt.objects.create(
            kind=SmsAttempt.Kind.LOGIN_CODE,
            mode=SmsAttempt.Mode.BULK,
            status=SmsAttempt.Status.REJECTED,
            created_at=NOW,
        )
        SmsAttempt.objects.create(
            kind=SmsAttempt.Kind.LOGIN_CODE,
            mode=SmsAttempt.Mode.BULK,
            status=SmsAttempt.Status.UNCERTAIN,
            created_at=NOW,
        )
        resp = client.get(reverse("admin:notifications_messaging_status"))

    sms_ctx = resp.context["sms_section"]
    body = resp.content.decode()
    assert sms_ctx["health_tone"] == "attention"
    assert sms_ctx["period_counts"]["failed_total"] == 1
    assert sms_ctx["period_counts"]["uncertain"] == 1
    assert "پذیرفته‌شده در دوره" in body
    assert "نامشخص: ۱" in body
    assert "سقف دوره‌ی ۲۴ ساعته" in body
