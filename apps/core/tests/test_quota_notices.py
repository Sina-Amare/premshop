"""The mail and SMS notice on top of every panel page: one line that says what is wrong,
never two paragraphs that push the page down, and never less than the whole truth."""

import re

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from apps.accounts.models import User
from apps.core.quota_notices import mail_lines, notices, sms_lines

MAIL = {"daily": 170, "daily_limit": 200, "monthly": 800, "monthly_limit": 1000}
SMS = {"daily_used": 300, "daily_limit": 300}


def drawn(mail=None, sms=None) -> list[str]:
    return [
        render_to_string("admin/quota_notice.html", {"notice": notice})
        for notice in notices(mail, sms)
    ]


def test_healthy_sending_says_nothing_unless_the_page_asks():
    assert notices(MAIL, SMS) == []
    [notice] = notices({**MAIL, "show_reading": True}, None)
    assert notice.tone == "info" and "ایمیل‌ها مثل همیشه فرستاده می‌شوند." in notice.lines[0].text
    # An account that may not see a quota has none in its context.
    assert notices(None, None) == []


@pytest.mark.django_db
def test_several_failures_stay_one_notice_and_what_stops_sending_reads_first():
    quota = {**SMS, "error": True, "provider_error": "stale", "daily_exhausted": True}
    [html] = drawn(sms={**quota, "report_error": "archive_failed"})
    assert html.count('role="status"') == 1 and 'data-panel-notice="error"' in html
    assert html.count('class="panel-notice__body"') == 1
    exhausted = "<strong>سقف روزانه‌ی پیامک فروشگاه پر شده است."
    assert exhausted in html
    for text in ("وضعیت SMS.ir به‌روز نیست.", "نتوانستیم آرشیو گزارش‌های SMS.ir را بخوانیم."):
        assert html.index(exhausted) < html.index(text)
    assert f'href="{reverse("admin:notifications_messaging_status")}"' in html


@pytest.mark.django_db
def test_mail_and_sms_are_told_apart():
    mail, sms = drawn(
        mail={**MAIL, "error": True, "exhausted": True},
        sms={**SMS, "error": True, "unavailable": 1},
    )
    assert "data-mail-quota" in mail and "<strong>سهمیه‌ی ایمیل تمام شده است." in mail
    assert "data-sms-quota" in sms and "وضعیت ارسال پیامک در دسترس نیست" in sms


@pytest.mark.parametrize(
    "state,words",
    [
        ({"unavailable": True}, "فقط ایمیل‌های امنیتی"),
        ({"exhausted": True}, "سهمیه‌ی ایمیل تمام شده است"),
        ({"provider_full": True}, "سهمیه‌ی ماهانه‌ی SMTP2GO پر شده است"),
        ({"provider_error": "gap"}, "بیش از ۵ ایمیل"),
        ({"provider_error": "failed"}, "نتوانستیم شمارش SMTP2GO را بخوانیم"),
        ({"provider_error": "stale"}, "شمارش SMTP2GO به‌روز نیست"),
        ({"reserve": True, "warning": True}, "نگه داشته‌ایم"),
        ({"warning": True}, "به سقف سهمیه نزدیک شده است"),
    ],
)
def test_every_mail_problem_has_its_sentence(state, words):
    assert any(words in line.text for line in mail_lines({**MAIL, **state}))


@pytest.mark.parametrize(
    "state,words",
    [
        ({"unavailable": True}, "در دسترس نیست"),
        ({"daily_exhausted": True}, "سقف روزانه"),
        ({"provider_error": "empty"}, "اعتبار SMS.ir تمام شده است"),
        ({"provider_error": "failed"}, "نتوانستیم وضعیت SMS.ir را بخوانیم"),
        ({"provider_error": "stale"}, "وضعیت SMS.ir به‌روز نیست"),
        ({"low_credit": True}, "اعتبار SMS.ir کم شده است"),
        ({"daily_warning": True}, "بالا رفته است"),
        ({"daily_unavailable": True}, "شمارش سقف ۲۴ ساعته"),
        ({"report_error": "failed"}, "گزارش تحویل SMS.ir را بخوانیم"),
        ({"report_error": "stale"}, "گزارش تحویل SMS.ir به‌روز نیست"),
        ({"report_error": "archive_failed"}, "آرشیو گزارش‌های SMS.ir را بخوانیم"),
        ({"report_error": "archive_partial"}, "۵۰۰۰"),
        ({"report_error": "archive_stale"}, "آرشیو گزارش‌های SMS.ir به‌روز نیست"),
    ],
)
def test_every_sms_problem_has_its_sentence(state, words):
    assert any(words in line.text for line in sms_lines({**SMS, **state}))


@pytest.mark.django_db
def test_the_status_page_says_the_same_and_does_not_repeat_the_notice(client, settings):
    settings.EMAIL_QUOTA_RESET_DATE = ""
    client.force_login(User.objects.create_superuser("owner@example.test"))
    words = "فعلاً فقط ایمیل‌های امنیتی را می‌فرستیم"
    home = client.get(reverse("admin:index")).content.decode()
    status = client.get(reverse("admin:notifications_messaging_status")).content.decode()
    assert "data-mail-quota" in home and home.count(words) == 1
    assert "data-mail-quota" not in status and status.count(words) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.browser
@pytest.mark.parametrize("width", [320, 1440])
def test_the_notice_is_one_short_line_with_a_reachable_link(browser, live_server, client, width):
    from django.test import override_settings
    from playwright.sync_api import expect

    from apps.core.tests.test_panel_session import browser_cookies

    owner = User.objects.create_superuser("owner@example.test", "fixture-passphrase-792!")
    client.force_login(owner)
    context = browser.new_context(viewport={"width": width, "height": 900})
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        with override_settings(EMAIL_QUOTA_RESET_DATE=""):
            page.goto(live_server.url + reverse("admin:index"))
        notice = page.locator("[data-mail-quota]")
        expect(notice).to_be_visible()
        expect(notice).to_have_attribute("role", "status")
        link = notice.get_by_role("link", name="وضعیت ارسال‌ها")
        height, link_height = (
            notice.evaluate("el => el.offsetHeight"),
            link.evaluate("el => el.getBoundingClientRect().height"),
        )
        assert height <= (64 if width == 1440 else 200), height
        assert link_height >= 44, link_height
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        assert re.search(r"خطا", notice.inner_text())
    finally:
        context.close()
