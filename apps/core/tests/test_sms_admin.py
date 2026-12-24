"""Read-only SMS history admin, hashed phone search, and global SMS warning banner."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from time_machine import travel

from apps.accounts.models import User
from apps.core import sms_log
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.models import SmsAttempt, SmsCreditReading

NOW = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
PHONE = "09123456789"
pytestmark = pytest.mark.django_db


def staff_client(client, phone: str, *codenames: str):
    user = User.objects.create_user(phone=phone, is_staff=True)
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    client.force_login(user, backend=PASSWORD_BACKEND)
    return user


def test_sms_admin_search_hashes_mobile_and_stays_read_only(client):
    owner = User.objects.create_superuser("sms-owner@example.test", "owner-password")
    row = SmsAttempt.objects.create(
        kind=SmsAttempt.Kind.LOGIN_CODE,
        mode=SmsAttempt.Mode.BULK,
        recipient_hash=sms_log.phone_fingerprint(PHONE),
        status=SmsAttempt.Status.ACCEPTED,
        delivery_state=SmsAttempt.DeliveryState.DELIVERED,
        http_status=200,
        provider_status=1,
        message_id=7001,
        cost=Decimal("1.00"),
    )
    client.force_login(owner, backend=PASSWORD_BACKEND)
    url = reverse("admin:core_smsattempt_changelist")

    response = client.post(url, {"recipient": " +98 912-345-6789 "})
    assert response.status_code == 302
    assert "912" not in response.url and "345" not in response.url
    found = client.get(response.url)
    assert found.status_code == 200
    assert found.context["cl"].result_count == 1
    raw_query = client.get(url, {"q": PHONE})
    assert raw_query.status_code == 200
    assert raw_query.context["cl"].result_count == 0
    assert PHONE not in raw_query.content.decode()

    valid_hash = sms_log.phone_fingerprint(PHONE)
    for query in (f"?q={PHONE}&q={valid_hash}", f"?q={valid_hash}&q={PHONE}"):
        repeated = client.get(url + query)
        assert repeated.status_code == 200
        assert repeated.context["cl"].result_count == 0
        assert PHONE not in repeated.content.decode()

    detail = client.get(reverse("admin:core_smsattempt_change", args=[row.pk]))
    assert detail.status_code == 200
    assert row.recipient_hash not in detail.content.decode()

    assert client.post(reverse("admin:core_smsattempt_add"), {}).status_code == 403
    assert (
        client.post(reverse("admin:core_smsattempt_change", args=[row.pk]), {}).status_code == 403
    )
    assert (
        client.post(reverse("admin:core_smsattempt_delete", args=[row.pk]), {}).status_code == 403
    )


def test_sms_banner_respects_view_smsattempt_permission_and_tones(client, settings):
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "test-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    with travel(NOW, tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW,
            read_at=NOW,
            credit=Decimal("30.00"),
            outcome=SmsCreditReading.Outcome.READ,
        )
        # Staff without core.view_smsattempt never sees sms_quota context or banner.
        staff_client(client, "09120000091", "view_mailattempt")
        index_no_perm = client.get(reverse("admin:index"))
        assert "sms_quota" not in index_no_perm.context
        assert "data-sms-quota" not in index_no_perm.content.decode()

        # Staff with core.view_smsattempt sees warning banner globally for low credit (< 50).
        staff_client(client, "09120000092", "view_smsattempt")
        index_low = client.get(reverse("admin:index"))
        assert 'data-sms-quota data-panel-notice="warning"' in index_low.content.decode()

    # Low credit (49) AND failed archive must show BOTH the top-up prompt and the archive error.
    with travel(NOW + timedelta(seconds=30), tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW + timedelta(seconds=30),
            read_at=NOW + timedelta(seconds=30),
            credit=Decimal("49.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW + timedelta(seconds=30),
            archive_outcome=SmsCreditReading.Outcome.FAILED,
            archive_attempted_at=NOW + timedelta(seconds=30),
        )
        index_both = client.get(reverse("admin:index"))
        body_both = index_both.content.decode()
        assert 'data-sms-quota data-panel-notice="warning"' in body_both
        assert "اعتبار SMS.ir کم شده است. پیش از تمام شدن، آن را شارژ کنید." in body_both
        assert "آخرین تلاش برای گرفتن آرشیو گزارش‌های SMS.ir ناموفق بود." in body_both

    # Healthy credit (> 50) with fresh reports: quiet on index, info card on SMS changelist.
    with travel(NOW + timedelta(minutes=1), tick=False):
        SmsCreditReading.objects.create(
            started_at=NOW + timedelta(minutes=1),
            read_at=NOW + timedelta(minutes=1),
            credit=Decimal("385.00"),
            outcome=SmsCreditReading.Outcome.READ,
            live_outcome=SmsCreditReading.Outcome.READ,
            live_synced_at=NOW + timedelta(minutes=1),
            archive_outcome=SmsCreditReading.Outcome.READ,
            archive_synced_at=NOW + timedelta(minutes=1),
            archive_attempted_at=NOW + timedelta(minutes=1),
        )
        index_ok = client.get(reverse("admin:index"))
        assert "data-sms-quota" not in index_ok.content.decode()
        changelist = client.get(reverse("admin:core_smsattempt_changelist"))
        assert 'data-sms-quota data-panel-notice="info"' in changelist.content.decode()

    # Stale reading (>= 15m): told on the first page, where what needs a look is gathered.
    with travel(NOW + timedelta(minutes=17), tick=False):
        index_stale = client.get(reverse("admin:index"))
        assert 'data-sms-quota data-panel-notice="warning"' in index_stale.content.decode()
