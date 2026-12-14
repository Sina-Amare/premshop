"""Browser checks for the unified messaging status page and private SMS history search."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.core import sms_log
from apps.core.models import MailAttempt, MailCycleReading, SmsAttempt, SmsCreditReading
from apps.notifications.models import Notification
from apps.orders.tests.conftest import buyer as buyer
from apps.orders.tests.conftest import plan as plan
from apps.orders.tests.test_customer_browser import context_for
from apps.orders.tests.test_queue_admin import make_order

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]
PHONE = "09123456789"


@pytest.mark.parametrize("width", [390, 1440])
def test_messaging_status_page_renders_all_sections_cleanly_in_light_and_dark(
    browser, live_server, settings, buyer, plan, width, tmp_path
):
    now = datetime.now(UTC)
    settings.SMTP2GO_API_KEY = "browser-smtp-key"  # noqa: S105
    settings.EMAIL_QUOTA_RESET_DATE = now.date().replace(day=1).isoformat()
    settings.EMAIL_QUOTA_STARTING_USAGE = 5
    settings.SMS_BACKEND = "smsir"
    settings.SMS_IR_API_KEY = "browser-smsir-key"  # noqa: S105
    settings.SMS_IR_LINE_NUMBER = "500032685089846"

    MailCycleReading.objects.create(
        started_at=now,
        read_at=now,
        cycle_start=now.replace(day=1, hour=0, minute=0, second=0, microsecond=0),
        used=8,
        allowance=1000,
        local_used=8,
        outcome=MailCycleReading.Outcome.READ,
    )
    SmsCreditReading.objects.create(
        started_at=now,
        read_at=now,
        credit=Decimal("385.00"),
        outcome=SmsCreditReading.Outcome.READ,
        archive_synced_at=now,
    )
    MailAttempt.objects.create(
        template="payment_confirmed",
        recipient_hash="a" * 64,
        status=MailAttempt.Status.ACCEPTED,
        smtp_code=250,
        created_at=now - timedelta(minutes=10),
    )
    SmsAttempt.objects.create(
        kind=SmsAttempt.Kind.LOGIN_CODE,
        mode=SmsAttempt.Mode.BULK,
        recipient_hash=sms_log.phone_fingerprint(PHONE),
        status=SmsAttempt.Status.ACCEPTED,
        delivery_state=SmsAttempt.DeliveryState.DELIVERED,
        http_status=200,
        provider_status=1,
        message_id=50001,
        cost=Decimal("1.00"),
        created_at=now - timedelta(minutes=5),
    )
    order = make_order(buyer, plan, "QUEUED")
    Notification.objects.create(
        order=order,
        dedupe_key="browser-ms-1",
        template_name=Notification.Template.PAYMENT,
        channel=Notification.Channel.TELEGRAM,
        recipient="buyer@example.test",
        chat_id=999111,
        subject="s",
        text_body="t",
        html_body="h",
        status=Notification.Status.SENT,
        created_at=now - timedelta(minutes=5),
    )

    operator = User.objects.create_superuser("status-browser@example.test")
    context = context_for(browser, live_server, operator, width)
    page = context.new_page()
    path = reverse("admin:notifications_messaging_status")
    try:
        page.goto(live_server.url + path)
        expect(page).to_have_url(live_server.url + path)
        for section in ("email", "sms", "notifications"):
            expect(page.locator(f'[data-section="{section}"]')).to_be_visible()
        expect(page.locator('[data-section="sms"]')).to_contain_text("۳۸۵")
        assert page.locator("html").get_attribute("dir") == "rtl"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        refresh_box = page.locator(".status-refresh-btn").bounding_box()
        assert refresh_box and refresh_box["height"] >= 40
        page.evaluate("document.fonts.ready")
        page.screenshot(path=str(tmp_path / f"status-light-{width}.png"), full_page=True)

        page.emulate_media(color_scheme="dark")
        page.reload()
        expect(page.locator("html.dark")).to_have_count(1)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=str(tmp_path / f"status-dark-{width}.png"), full_page=True)

        # Period switch works in the browser.
        page.locator('.report-periods a[href="?period=today"]').click()
        expect(page).to_have_url(live_server.url + path + "?period=today")
        expect(page.locator('[data-section="sms"]')).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_sms_history_search_validates_and_hides_mobile_in_browser(
    browser, live_server, width
):
    SmsAttempt.objects.create(
        kind=SmsAttempt.Kind.LOGIN_CODE,
        mode=SmsAttempt.Mode.BULK,
        recipient_hash=sms_log.phone_fingerprint(PHONE),
        status=SmsAttempt.Status.ACCEPTED,
        delivery_state=SmsAttempt.DeliveryState.DELIVERED,
        http_status=200,
        provider_status=1,
        message_id=50002,
        cost=Decimal("1.00"),
    )
    operator = User.objects.create_superuser("sms-browser@example.test")
    context = context_for(browser, live_server, operator, width)
    page = context.new_page()
    path = reverse("admin:core_smsattempt_changelist")
    try:
        page.goto(live_server.url + path)
        expect(page.locator("#searchbar")).to_be_visible()
        assert page.locator("#searchbar").bounding_box()["height"] >= 44
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

        page.locator("#searchbar").fill("1234")
        page.locator("#changelist-search button").click()
        expect(page.get_by_text("شماره‌ی موبایل را کامل وارد کنید.")).to_be_visible()

        page.locator("#searchbar").fill(PHONE)
        page.locator("#changelist-search button").click()
        expect(page).to_have_url(
            live_server.url + path + "?q=" + sms_log.phone_fingerprint(PHONE)
        )
        assert PHONE not in page.content()
    finally:
        context.close()
