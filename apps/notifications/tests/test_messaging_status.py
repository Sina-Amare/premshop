"""Unified messaging status page: sections, permissions, period filters, and refresh cooldown."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.urls import reverse
from django.utils.html import strip_tags
from time_machine import travel

from apps.accounts.models import User
from apps.catalog.tests.test_supplier_worker import _configure_primary
from apps.core import mail_cycle, ratelimit, sms_log, sms_status, workers
from apps.core import tasks as core_tasks
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.formatting import panel_moment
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


def sms_reports(response) -> dict[str, str]:
    """The state of each report SMS.ir gives, in words; empty when one state fits all three."""
    return {row["key"]: str(row["state"]) for row in response.context["sms_section"]["reports"]}


FRESH, OLD, FAILED = "به‌روز", "به‌روز نیست", "ناموفق"
ASKED, FAILED_FOR_NOW = "در انتظار به‌روزرسانی", "ناموفق (در انتظار نوبت بعدی)"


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


def test_manual_refresh_queues_huey_tasks_per_permission_and_reports_reading_states(
    client, settings, monkeypatch
):
    from huey.contrib.djhuey import HUEY

    settings.SMTP2GO_API_KEY = "test-smtp-key"  # noqa: S105
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    sync_calls: list[str] = []
    monkeypatch.setattr(mail_cycle, "poll", lambda: sync_calls.append("email") or True)
    monkeypatch.setattr(sms_status, "poll", lambda: sync_calls.append("sms") or True)

    url = reverse("admin:notifications_messaging_status")

    # Notifications-only user has no upstream provider to refresh and consumes no cooldowns.
    staff_with(client, "09120000104", "view_notification")
    with travel(NOW, tick=False):
        notif_resp = client.post(url, follow=True)
        assert notif_resp.status_code == 200
        assert sync_calls == []
        assert HUEY.pending() == []

    # SMS-only user queues only read_sms_status through Huey (never runs synchronously),
    # shows waiting status on the redirected page, and consumes only SMS cooldown.
    staff_with(client, "09120000105", "view_smsattempt")
    with travel(NOW, tick=False):
        sms_resp = client.post(url, {"period": "7"}, follow=True)
        assert sms_resp.redirect_chain[-1][0] == f"{url}?period=7"
        assert sync_calls == []
        pending = HUEY.pending()
        assert [task.name for task in pending] == ["read_sms_status"]
        sms_body = sms_resp.content.decode()
        assert "به‌روزرسانی شروع شد." in sms_body
        assert "در انتظار به‌روزرسانی" in sms_body

        # Immediate second SMS refresh hits SMS cooldown and does not enqueue another task.
        client.post(url, {"period": "7"})
        assert len(HUEY.pending()) == 1

    # Email-only user is NOT blocked by SMS's cooldown and queues read_mail_cycle.
    staff_with(client, "09120000106", "view_mailattempt")
    with travel(NOW, tick=False):
        email_resp = client.post(url, follow=True)
        assert sync_calls == []
        assert [task.name for task in HUEY.pending()] == ["read_sms_status", "read_mail_cycle"]
        assert "در انتظار به‌روزرسانی" in email_resp.content.decode()

    # Clear queued tasks before testing partial enqueue failure isolation.
    while HUEY.dequeue() is not None:
        pass

    # After cooldown, a broker enqueue error on one provider does not block the other
    # and reports a partial warning rather than full success.
    owner = User.objects.create_superuser("refresh-owner@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    monkeypatch.setattr(
        core_tasks,
        "read_mail_cycle",
        lambda: (_ for _ in ()).throw(RuntimeError("broker down")),
    )
    with travel(NOW + timedelta(seconds=61), tick=False):
        partial = client.post(url, follow=True)
        assert sync_calls == []
        assert [task.name for task in HUEY.pending()] == ["read_sms_status"]
        assert "به‌روزرسانی فقط برای بعضی بخش‌ها شروع شد" in partial.content.decode()


def test_readings_strip_shows_succeeded_failed_cooldown_and_resume_states(client, settings):
    settings.SMTP2GO_API_KEY = "test-smtp-key"  # noqa: S105
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    owner = User.objects.create_superuser("readings-owner@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    url = reverse("admin:notifications_messaging_status")

    # Low credit (49) + live succeeded + archive failed in cooldown:
    # shows low-credit prompt independently AND shows archive as failed-waiting, not healthy.
    with travel(NOW, tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW,
            read_at=NOW,
            credit=Decimal("49.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW,
            archive_outcome=SmsCreditReading.Outcome.FAILED,
            archive_attempted_at=NOW,
        )
        resp = client.get(url)
    body = resp.content.decode()
    assert sms_reports(resp) == {"credit": FRESH, "live": FRESH, "archive": FAILED_FOR_NOW}
    assert FAILED_FOR_NOW in body
    assert "اعتبار SMS.ir کم شده است. پیش از تمام شدن، آن را شارژ کنید." in body
    assert "آخرین تلاش برای گرفتن آرشیو گزارش‌های SMS.ir ناموفق بود." in body

    # Rate limit on page 2 retains cursor 2 with FAILED outcome: must show failure + cooldown,
    # never "Waiting for remaining pages".
    with travel(NOW + timedelta(minutes=8), tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW + timedelta(minutes=8),
            read_at=NOW + timedelta(minutes=8),
            credit=Decimal("385.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW + timedelta(minutes=8),
            archive_outcome=SmsCreditReading.ArchiveOutcome.FAILED,
            archive_attempted_at=NOW + timedelta(minutes=8),
            archive_next_page=2,
            archive_window_from=int((NOW - timedelta(days=30)).timestamp()),
            archive_window_to=int(NOW.timestamp()),
        )
        resp_fail2 = client.get(url)
    body_fail2 = resp_fail2.content.decode()
    assert sms_reports(resp_fail2)["archive"] == FAILED_FOR_NOW
    assert FAILED_FOR_NOW in body_fail2
    assert "در حال دریافت" not in body_fail2

    # Archive paused cleanly after 500 rows with page 6 pending resume: shows waiting-to-resume.
    with travel(NOW + timedelta(minutes=16), tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW + timedelta(minutes=16),
            read_at=NOW + timedelta(minutes=16),
            credit=Decimal("385.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW + timedelta(minutes=16),
            archive_outcome=SmsCreditReading.ArchiveOutcome.PAUSED,
            archive_attempted_at=NOW + timedelta(minutes=16),
            archive_next_page=6,
            archive_window_from=int((NOW - timedelta(days=30)).timestamp()),
            archive_window_to=int(NOW.timestamp()),
        )
        resp2 = client.get(url)
    body2 = resp2.content.decode()
    assert sms_reports(resp2)["archive"] == "در حال دریافت"
    assert "در حال دریافت" in body2
    assert "آخرین تلاش برای گرفتن آرشیو گزارش‌های SMS.ir ناموفق بود." not in body2

    # Archive capped at 5,000 rows reports a terminal partial state and warning banner,
    # and keeps that warning even when manual Refresh is clicked 20m later on the same day.
    from_ts, to_ts = sms_log.archive_window_bounds(NOW + timedelta(minutes=32))
    with travel(NOW + timedelta(minutes=32), tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW + timedelta(minutes=32),
            read_at=NOW + timedelta(minutes=32),
            credit=Decimal("385.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW + timedelta(minutes=32),
            archive_outcome=SmsCreditReading.ArchiveOutcome.PARTIAL,
            archive_attempted_at=NOW + timedelta(minutes=32),
            archive_next_page=None,
            archive_window_from=from_ts,
            archive_window_to=to_ts,
            archive_window_opened_at=NOW,
        )
        resp3 = client.get(url)
    body3 = resp3.content.decode()
    partial = "ناقص (بیش از ۵۰۰۰ پیامک)"
    assert sms_reports(resp3)["archive"] == partial
    assert partial in body3
    assert "بیش از ۵۰۰۰ پیامک دارد" in body3

    with travel(NOW + timedelta(minutes=52), tick=False):
        resp_refresh_partial = client.post(url, follow=True)
    assert sms_reports(resp_refresh_partial) == {
        "credit": ASKED,
        "live": ASKED,
        "archive": partial,
    }


@pytest.mark.django_db(transaction=True)
def test_queued_refresh_resolves_after_huey_execution_without_hiding_failed_archive(
    client, settings, monkeypatch
):
    from huey.contrib.djhuey import HUEY

    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    owner = User.objects.create_superuser("e2e-refresh@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    url = reverse("admin:notifications_messaging_status")

    # Archive failed at NOW and is inside its 15-minute retry cooldown.
    with travel(NOW, tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW,
            read_at=NOW,
            credit=Decimal("385.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW,
            archive_outcome=SmsCreditReading.Outcome.FAILED,
            archive_attempted_at=NOW,
        )

    # Clicking Refresh at NOW+1m queues Huey; credit & live show waiting, archive stays failed-waiting.
    with travel(NOW + timedelta(minutes=1), tick=False):
        queued_resp = client.post(url, follow=True)
        assert sms_reports(queued_resp) == {
            "credit": ASKED,
            "live": ASKED,
            "archive": FAILED_FOR_NOW,
        }

    # Simulate Huey worker executing read_sms_status at NOW+1m2s (credit+live ok, archive skipped).
    def run_poll() -> bool:
        SmsCreditReading.objects.create(
            started_at=NOW + timedelta(minutes=1, seconds=2),
            read_at=NOW + timedelta(minutes=1, seconds=2),
            credit=Decimal("384.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW + timedelta(minutes=1, seconds=2),
            archive_outcome="",
            archive_attempted_at=None,
        )
        return False

    monkeypatch.setattr(sms_status, "poll", run_poll)
    task = HUEY.dequeue()
    assert task is not None and task.name == "read_sms_status"
    HUEY.execute(task)

    # After Huey finishes, credit & live are current while archive remains failed-in-cooldown.
    with travel(NOW + timedelta(minutes=1, seconds=5), tick=False):
        done_resp = client.get(url)
    assert sms_reports(done_resp) == {"credit": FRESH, "live": FRESH, "archive": FAILED_FOR_NOW}
    assert FAILED_FOR_NOW in done_resp.content.decode()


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
    # A report that could not be read stops no message, so the section stays calm and says so.
    assert sms_ctx["health_tone"] == "done"
    assert sms_ctx["reading"]["doubt"].endswith("پیامک‌ها مثل همیشه فرستاده می‌شود.")
    assert sms_ctx["reading"]["doubt"] in body
    assert sms_reports(resp)["live"] == FAILED
    assert sms_ctx["period_counts"]["failed_total"] == 1
    assert sms_ctx["period_counts"]["uncertain"] == 1
    assert "پیامک‌های این دوره" in body and "۱ پذیرفته‌شده" in body
    assert "نامشخص: ۱" in body
    assert "سهمیه‌ی ۲۴ ساعته‌ی فروشگاه" in body


def test_sms_readings_compute_each_reports_staleness_independently(client, settings):
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    owner = User.objects.create_superuser("stale-owner@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    url = reverse("admin:notifications_messaging_status")

    with travel(NOW, tick=False):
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

    # Worker stopped for 20 minutes: credit and live (>= 15m) are stale, archive (< 60m) is current.
    with travel(NOW + timedelta(minutes=20), tick=False):
        resp_20 = client.get(url)
    assert sms_reports(resp_20) == {"credit": OLD, "live": OLD, "archive": FRESH}

    # Worker stopped for 80 minutes: credit, live, AND archive (>= 60m) are all stale.
    with travel(NOW + timedelta(minutes=80), tick=False):
        resp_80 = client.get(url)
    # One sentence says it for the three of them, once.
    assert sms_reports(resp_80) == {}
    assert resp_80.content.decode().count("آخرین وضعیت SMS.ir مربوط به") == 1
    assert OLD not in resp_80.content.decode()

    # Fresh credit + failed live report must NOT mask an 80-minute-old archive sync as current.
    with travel(NOW + timedelta(minutes=80), tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW + timedelta(minutes=80),
            read_at=NOW + timedelta(minutes=80),
            credit=Decimal("385.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.FAILED,
            live_synced_at=NOW,
            archive_outcome="",
            archive_synced_at=NOW,
            archive_attempted_at=None,
        )
        resp_masked = client.get(url)
    assert sms_reports(resp_masked) == {"credit": FRESH, "live": FAILED, "archive": OLD}


@pytest.mark.django_db(transaction=True)
def test_redis_outage_preserves_stored_readings_and_reports_clean_refresh_error(
    client, settings, monkeypatch
):
    from django.core.cache import cache
    from redis.exceptions import ConnectionError as RedisConnectionError

    settings.SMTP2GO_API_KEY = "test-smtp-key"  # noqa: S105
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-02"
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    owner = User.objects.create_superuser("redis-owner@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    url = reverse("admin:notifications_messaging_status")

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
            archive_outcome=SmsCreditReading.ArchiveOutcome.READ,
            archive_synced_at=NOW,
            archive_attempted_at=NOW,
        )

    def fail_redis(*args, **kwargs):
        raise RedisConnectionError("redis down")

    enqueued: list[str] = []
    monkeypatch.setattr(core_tasks, "read_mail_cycle", lambda: enqueued.append("email"))
    monkeypatch.setattr(core_tasks, "read_sms_status", lambda: enqueued.append("sms"))

    # 1. Full Redis loss on GET: page returns 200 with stored SMTP2GO and SMS.ir readings.
    with monkeypatch.context() as mp:
        mp.setattr(cache, "get", fail_redis)
        with travel(NOW, tick=False):
            resp_get = client.get(url)
    assert resp_get.status_code == 200
    body_get = resp_get.content.decode()
    assert resp_get.context["email_section"]["reading"]["doubt"] == ""
    assert resp_get.context["sms_section"]["quota"]["credit"] == Decimal("385.00")
    assert resp_get.context["sms_section"]["quota"]["daily_unavailable"] is True
    # What SMS.ir told is still the truth; only the shop's own count is missing, and is named.
    assert sms_reports(resp_get) == {}
    doubt = resp_get.context["sms_section"]["reading"]["doubt"]
    assert doubt.startswith("شمارش پیامک‌های ۲۴ ساعت گذشته فعلاً در دسترس نیست.")
    assert "۳۸۵" in body_get

    # 2. Redis loss on POST cooldown check: does NOT bypass cooldown or call tasks; clean error.
    with monkeypatch.context() as mp:
        mp.setattr(cache, "add", fail_redis)
        mp.setattr(cache, "get", fail_redis)
        with travel(NOW, tick=False):
            resp_post = client.post(url, follow=True)
    assert resp_post.status_code == 200
    assert enqueued == []
    assert "به‌روزرسانی شروع نشد" in resp_post.content.decode()

    # 3. Enqueue fails AND cooldown cleanup cache.delete also fails: clean error, no 500/503.
    with monkeypatch.context() as mp:
        mp.setattr(core_tasks, "read_mail_cycle", fail_redis)
        mp.setattr(core_tasks, "read_sms_status", fail_redis)
        mp.setattr(cache, "delete", fail_redis)
        with travel(NOW, tick=False):
            resp_del = client.post(url, follow=True)
    assert resp_del.status_code == 200
    assert "به‌روزرسانی شروع نشد" in resp_del.content.decode()

    # 4. Enqueue succeeds, then pending-marker cache.set fails: still reports queued cleanly.
    with monkeypatch.context() as mp:
        mp.setattr(cache, "set", fail_redis)
        with travel(NOW + timedelta(seconds=61), tick=False):
            resp_set = client.post(url, follow=True)
    assert resp_set.status_code == 200
    assert enqueued == ["email", "sms"]
    assert "به‌روزرسانی شروع شد." in resp_set.content.decode()


@pytest.mark.django_db(transaction=True)
def test_older_in_flight_poll_finishing_after_click_does_not_clear_waiting_state(client, settings):
    from huey.contrib.djhuey import HUEY

    settings.SMTP2GO_API_KEY = "test-smtp-key"  # noqa: S105
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-02"
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    while HUEY.dequeue() is not None:
        pass

    owner = User.objects.create_superuser("race-owner@example.test", "owner-password")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    url = reverse("admin:notifications_messaging_status")

    # Click Refresh at NOW: both email and sms enter waiting state.
    with travel(NOW, tick=False):
        client.post(url)

    # An already-running scheduled poll (started BEFORE the click at NOW-5s) finishes at NOW+3s.
    with travel(NOW + timedelta(seconds=3), tick=False):
        MailCycleReading.objects.create(
            started_at=NOW - timedelta(seconds=5),
            read_at=NOW + timedelta(seconds=3),
            cycle_start=datetime(2026, 12, 2, tzinfo=UTC),
            used=8,
            allowance=1000,
            local_used=8,
            outcome=MailCycleReading.Outcome.READ,
        )
        SmsCreditReading.objects.create(
            started_at=NOW - timedelta(seconds=5),
            read_at=NOW + timedelta(seconds=3),
            credit=Decimal("385.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW + timedelta(seconds=3),
            archive_outcome=SmsCreditReading.ArchiveOutcome.READ,
            archive_synced_at=NOW + timedelta(seconds=3),
            archive_attempted_at=NOW - timedelta(seconds=5),
        )
        mid_resp = client.get(url)

    for section in ("email_section", "sms_section"):
        assert mid_resp.context[section]["reading"]["waiting"], section
    assert mid_resp.content.decode().count(ASKED) >= 2

    # Once a poll that started AT or AFTER the click finishes, waiting clears cleanly.
    with travel(NOW + timedelta(seconds=6), tick=False):
        MailCycleReading.objects.create(
            started_at=NOW + timedelta(seconds=5),
            read_at=NOW + timedelta(seconds=6),
            cycle_start=datetime(2026, 12, 2, tzinfo=UTC),
            used=9,
            allowance=1000,
            local_used=9,
            outcome=MailCycleReading.Outcome.READ,
        )
        SmsCreditReading.objects.create(
            started_at=NOW + timedelta(seconds=5),
            read_at=NOW + timedelta(seconds=6),
            credit=Decimal("384.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW + timedelta(seconds=6),
            archive_outcome="",
            archive_attempted_at=None,
        )
        done_resp = client.get(url)

    for section in ("email_section", "sms_section"):
        assert not done_resp.context[section]["reading"]["waiting"], section
    assert ASKED not in done_resp.content.decode()

    # Clicking Refresh at the exact same timestamp as an existing reading still waits for a new row.
    same_ts = NOW + timedelta(seconds=70)
    with travel(same_ts, tick=False):
        MailCycleReading.objects.create(
            started_at=same_ts,
            read_at=same_ts,
            cycle_start=datetime(2026, 12, 2, tzinfo=UTC),
            used=10,
            allowance=1000,
            local_used=10,
            outcome=MailCycleReading.Outcome.READ,
        )
        same_resp = client.post(url, follow=True)
    assert same_resp.context["email_section"]["reading"]["waiting"]

    while HUEY.dequeue() is not None:
        pass


def test_the_figures_name_what_is_used_up_and_when_it_frees_up(client, settings):
    """Colour marks the figure that is the problem, never the healthy one beside it."""
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-02"
    settings.EMAIL_QUOTA_STARTING_USAGE = 1000
    owner = User.objects.create_superuser("figures-owner@example.test")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    with travel(NOW, tick=False):
        response = client.get(reverse("admin:notifications_messaging_status"))
    section = response.content.decode().split('data-section="email"', 1)[1]
    section = section.split('data-section="sms"', 1)[0]
    figures = section.split('<dl class="figure-list">', 1)[1].split("</dl>", 1)[0].split("<div")
    daily = next(row for row in figures if "سهمیه‌ی ۲۴ ساعته" in row)
    monthly = next(row for row in figures if "سهمیه‌ی این ماه" in row)
    assert 'data-tone="problem"' in monthly and "باقی‌مانده: ۰" in monthly
    assert "data-tone" not in daily
    assert "سهمیه‌ی ماهانه از" in section
    assert "سهمیه‌ی ایمیل تمام شده است" in section


def test_the_recent_rows_wait_behind_their_own_line(client):
    owner = User.objects.create_superuser("recent-owner@example.test")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    url = reverse("admin:notifications_messaging_status")
    assert '<details class="status-fold">' not in client.get(url).content.decode()
    MailAttempt.objects.create(
        template="password_reset", recipient_hash="a" * 64, status=MailAttempt.Status.ACCEPTED
    )
    body = client.get(url).content.decode()
    fold = body.split('<details class="status-fold">', 1)[1].split("</details>", 1)[0]
    assert "آخرین ایمیل‌ها" in fold and "کد بازیابی رمز عبور" in fold


def test_every_count_of_the_messages_leads_to_the_messages_it_counted(client, buyer, plan):
    """A failed count gave no way to see which messages had failed."""
    client.force_login(
        User.objects.create_superuser("counts-owner@example.test"), backend=PASSWORD_BACKEND
    )
    order = make_order(buyer, plan, "QUEUED")
    Notification.objects.filter(order=order).delete()
    telegram, email = Notification.Channel.TELEGRAM, Notification.Channel.EMAIL
    recently, long_ago = NOW - timedelta(days=1), NOW - timedelta(days=20)
    for number, (status, channel, made, count) in enumerate(
        [
            ("sent", telegram, recently, 1),
            ("sent", email, recently, 2),
            ("sent", email, long_ago, 1),
            ("failed", email, recently, 3),
            ("failed", telegram, long_ago, 1),
            ("pending", email, long_ago, 2),
        ]
    ):
        for copy in range(count):
            Notification.objects.create(
                order=order,
                dedupe_key=f"counted-{number}-{copy}",
                template_name=Notification.Template.PAYMENT,
                channel=channel,
                recipient="buyer@example.test",
                chat_id=98765 if channel == telegram else None,
                status=status,
                created_at=made,
                sent_at=made if status == "sent" else None,
                next_attempt_at=NOW - timedelta(hours=1) if status == "pending" else None,
            )
    with travel(NOW, tick=False):
        page = client.get(reverse("admin:notifications_messaging_status"), {"period": "7"})
        rows = page.context["notifications_section"]["rows"]
        assert [row["count"] for row in rows] == [1, 2, 2, 3]
        assert "۲ پیام دیر شده است" in strip_tags(page.content.decode())
        messages = reverse("admin:notifications_notification_changelist")
        for row in rows:
            address = f"{messages}?{row['query']}"
            assert address.replace("&", "&amp;") in page.content.decode(), row["label"]
            assert client.get(address).context["cl"].result_count == row["count"], row["label"]


def test_a_service_that_sends_nothing_is_off_and_never_normal(client, settings):
    """A green «عادی» stood over a service that had no key."""
    client.force_login(
        User.objects.create_superuser("off-owner@example.test"), backend=PASSWORD_BACKEND
    )
    url = reverse("admin:notifications_messaging_status")
    settings.SMS_BACKEND = "fake"
    page = client.get(url)
    for name in ("email_section", "sms_section"):
        section = page.context[name]
        assert (section["health_tone"], str(section["health_label"])) == ("closed", "خاموش"), name
        assert str(section["off"]) in page.content.decode(), name
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"
    sms = client.get(url).context["sms_section"]
    assert not sms["off"] and str(sms["health_label"]) == "عادی"


def background_programs(client) -> tuple[str, dict[str, str]]:
    """What the section says of the programs together, and the words beside each of them."""
    body = client.get(reverse("admin:notifications_messaging_status")).content.decode()
    section = body.split('id="background"', 1)[1].split("</section>", 1)[0]
    pill = re.search(r'class="panel-pill"[^>]*>([^<]+)<', section)
    assert pill is not None
    rows = re.findall(r' data-program="([a-z]+)">(.*?)</dd>', section, re.S)
    return pill[1], {key: " ".join(strip_tags(row).split()) for key, row in rows}


def test_the_supplier_program_is_named_only_to_the_owner_of_a_shop_that_reads_lists(
    client, settings
):
    owner = User.objects.create_superuser("programs-owner@example.test")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    assert list(background_programs(client)[1]) == ["orders"]
    _configure_primary(settings)
    together, programs = background_programs(client)
    assert list(programs) == ["orders", "suppliers"]
    # Both run, so there is nothing to start.
    assert together == "روشن"
    for words in programs.values():
        assert "روشن" in words and "آخرین فعالیت:" in words and "manage.py" not in words
    staff_with(client, "09120000131", "view_smsattempt")
    assert list(background_programs(client)[1]) == ["orders"]


def test_a_program_that_is_off_says_since_when_and_how_it_is_started(client, settings):
    """Every page that finds a program off leads here, so this is where the matter ends."""
    _configure_primary(settings)
    owner = User.objects.create_superuser("start-owner@example.test")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    cache.clear()
    last = NOW - timedelta(hours=1)
    with travel(last, tick=False):
        workers.mark_seen(workers.ORDERS)
    with travel(NOW, tick=False):
        together, programs = background_programs(client)
        assert together == "متوقف"
        for key, words in {
            "orders": (
                "خاموش",
                f"آخرین فعالیت: {panel_moment(last)}",
                "uv run python manage.py run_huey",
                "سرویس worker را روشن کنید.",
            ),
            "suppliers": (
                "خاموش",
                "هنوز فعالیتی ثبت نشده است",
                "uv run python manage.py run_supplier_huey",
                "سرویس supplier-worker را روشن کنید.",
            ),
        }.items():
            for part in words:
                assert part in programs[key], (key, part)
        # The one that is back has nothing more to say; the section stays for the other.
        workers.mark_started(workers.ORDERS)
        together, programs = background_programs(client)
        assert together == "متوقف" and "manage.py" not in programs["orders"]
        assert "run_supplier_huey" in programs["suppliers"]


def test_programs_whose_traces_cannot_be_read_are_not_called_on(client, monkeypatch):
    """The home page said that Redis does not answer, and this page that everything runs."""
    staff_with(client, "09120000133", "view_mailattempt")
    silent = workers.State(is_off=False, last_seen=None)
    monkeypatch.setattr(workers, "state", lambda program, **_kwargs: silent)
    together, programs = background_programs(client)
    assert together == "نامشخص"
    assert "نامشخص" in programs["orders"] and "روشن" not in programs["orders"]
    page = client.get(reverse("admin:notifications_messaging_status")).content.decode()
    assert "ارتباط با Redis قطع است" in page


def test_a_refresh_asked_for_while_the_program_is_off_says_that_it_waits(client, settings):
    """It promised the new figures in a moment, from a program that nobody had started."""
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"
    staff_with(client, "09120000132", "view_smsattempt")
    cache.clear()
    page = client.post(reverse("admin:notifications_messaging_status"), follow=True)
    [message] = page.context["messages"]
    assert str(message) == (
        "برنامه‌ی کارهای خودکار فروشگاه خاموش است. وقتی روشنش کنید، این به‌روزرسانی "
        "هم انجام می‌شود."
    )


@pytest.mark.django_db(transaction=True)
def test_no_page_says_that_mail_goes_out_while_its_program_is_off(client, settings):
    """Order mail leaves only with the program, so the usual words would be false."""
    settings.EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    settings.SMTP2GO_API_KEY = "test-smtp-key"  # noqa: S105
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-02"
    owner = User.objects.create_superuser("mail-owner@example.test")
    client.force_login(owner, backend=PASSWORD_BACKEND)
    MailCycleReading.objects.create(
        started_at=NOW, read_at=NOW, cycle_start=datetime(2026, 12, 2, tzinfo=UTC), used=0
    )
    usual = "ایمیل‌ها مثل همیشه فرستاده می‌شود."
    status = reverse("admin:notifications_messaging_status")
    # Read a moment ago for the history, and hours ago for the status page, which then says so.
    for page, at in (
        (reverse("admin:core_mailattempt_changelist"), NOW),
        (status, NOW + timedelta(hours=18)),
    ):
        with travel(at, tick=False):
            workers.mark_seen(workers.ORDERS)
            assert usual in client.get(page).content.decode(), page
            cache.clear()
            response = client.get(page)
            assert usual not in response.content.decode(), page
    # Codes leave with the request that asks for them, so mail is neither well nor stopped.
    email = response.context["email_section"]
    assert (email["health_tone"], str(email["health_label"])) == (
        "attention",
        "فقط ایمیل‌های امنیتی",
    )
