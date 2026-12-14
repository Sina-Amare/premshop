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
            archive_synced_at=NOW,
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
    monkeypatch.setattr(mail_cycle, "poll", lambda: mail_calls.append(True))
    monkeypatch.setattr(
        sms_status, "poll", lambda *, force_archive=False: sms_calls.append(force_archive) or True
    )

    url = reverse("admin:notifications_messaging_status")
    staff_with(client, "09120000105", "view_smsattempt")

    with travel(NOW, tick=False):
        first = client.post(url, {"period": "7"})
        assert first.status_code == 302
        assert first["Location"] == f"{url}?period=7"
        assert mail_calls == []
        assert sms_calls == [True]

        # Immediate second refresh hits cooldown and skips upstream API calls.
        second = client.post(url, {"period": "7"})
        assert second.status_code == 302
        assert sms_calls == [True]

    # After 60 seconds, a superuser refreshes both providers.
    owner = User.objects.create_superuser("refresh-owner@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    with travel(NOW + timedelta(seconds=61), tick=False):
        third = client.post(url)
        assert third.status_code == 302
        assert mail_calls == [True]
        assert sms_calls == [True, True]
