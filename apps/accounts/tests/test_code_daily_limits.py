import contextlib
from unittest.mock import patch

import pytest
import time_machine
from django.urls import reverse

from apps.accounts import otp, services
from apps.accounts.models import User
from apps.accounts.tests.test_phone_sign_in import at, sms_code
from apps.core import ratelimit, sms

pytestmark = pytest.mark.django_db
PHONE = "09124445566"
IP = "127.0.0.1"


def budgets():
    return [
        (ratelimit.OTP_REQUESTS_PER_PHONE_DAILY, PHONE),
        (ratelimit.OTP_REQUESTS_PER_IP_DAILY, IP),
        (ratelimit.OTP_REQUESTS_PER_PHONE_COOLDOWN, PHONE),
        (ratelimit.OTP_REQUESTS_PER_PHONE, PHONE),
        (ratelimit.OTP_REQUESTS_PER_IP, IP),
    ]


@pytest.mark.parametrize("blocked", range(5))
def test_each_refusal_has_its_own_message_and_spends_no_other_budget(client, blocked):
    limit, subject = budgets()[blocked]
    for _ in range(limit.times):
        ratelimit.hit(limit, subject)
    before = [ratelimit.remaining(*budget) for budget in budgets()]
    response = client.post(reverse("login-code"), {"phone": PHONE}, HTTP_ACCEPT="application/json")
    assert response.status_code == 429
    expected = [
        services.TOO_MANY_CODES_DAILY,
        services.TOO_MANY_CODES_FROM_NETWORK_DAILY,
        services.CODE_COOLDOWN,
        services.TOO_MANY_CODES,
        services.TOO_MANY_CODES_FROM_NETWORK,
    ][blocked]
    message = response.json()["error"]
    assert message == expected
    assert ("۲۴ ساعت دیگر", "۲۴ ساعت دیگر", "دو دقیقه", "یک ساعت", "یک ساعت")[blocked] in message
    assert "دوباره" in message
    assert [ratelimit.remaining(*budget) for budget in budgets()] == before
    assert not sms.outbox


def test_daily_refusal_precedes_exhausted_short_windows(rf):
    for limit, subject in budgets():
        for _ in range(limit.times):
            ratelimit.hit(limit, subject)
    with pytest.raises(
        services.RateLimited, match="برای این شماره در ۲۴ ساعت فقط ۱۰ بار کد ورود پیامک می‌کنیم"
    ):
        services.request_login_code(at(rf), PHONE)


def refuse(mobile, code):
    raise sms.SmsNotSent(None)


def test_an_unsent_code_spends_only_the_two_minute_wait(rf, monkeypatch):
    monkeypatch.setattr(sms, "send_code", refuse)
    # A refused send is answered on the page, rather than escaping to the general
    # error page.
    with pytest.raises(services.CodeNotSent):
        services.request_login_code(at(rf), PHONE)
    assert [ratelimit.remaining(*budget) for budget in budgets()] == [10, 20, 0, 5, 10]


def test_an_outage_locks_out_neither_the_number_nor_its_network(rf):
    """Ten sends that never left shut a whole mobile network out for an hour."""
    with time_machine.travel("2026-11-03 10:00:00", tick=False) as clock:
        with patch.object(sms, "send_code", refuse):
            for number in range(10):
                with pytest.raises(services.CodeNotSent):
                    services.request_login_code(at(rf), f"0912000{number:04d}")
            for _ in range(5):
                with pytest.raises(services.CodeNotSent):
                    services.request_login_code(at(rf), PHONE)
                clock.shift(2 * 60)

        services.request_login_code(at(rf), PHONE)
        with pytest.raises(services.RateLimited, match="هر دو دقیقه"):
            services.request_login_code(at(rf), PHONE)
    assert sms.outbox[-1][0] == PHONE


def lose_the_answer(mobile, code, **kind):
    raise sms.SmsNotSent(502, uncertain=True)


def test_sends_without_an_answer_shut_no_network_out_and_leave_the_number_its_day(rf):
    """The message may have gone out, so the number keeps its hour and the shop pays for it."""
    with time_machine.travel("2026-11-03 10:00:00", tick=False) as clock:
        with patch.object(sms, "send_code", lose_the_answer):
            for number in range(20):
                assert services.request_login_code(at(rf), f"0912000{number:04d}").late
            for _ in range(5):
                assert services.request_login_code(at(rf), PHONE).late
                clock.shift(2 * 60)
            with pytest.raises(services.RateLimited, match="فقط ۵ بار"):
                services.request_login_code(at(rf), PHONE)
        assert [ratelimit.remaining(*budget) for budget in budgets()] == [10, 20, 1, 0, 10]
        shop = ratelimit.remaining(ratelimit.SMS_DAILY_BUDGET, "shop")
        assert shop == ratelimit.SMS_DAILY_BUDGET.times - 25

        clock.shift(60 * 60)
        services.request_login_code(at(rf), PHONE)
    assert sms.outbox[-1][0] == PHONE


def test_a_network_past_its_returns_pays_for_sends_without_an_answer(rf):
    asked = []
    with patch.object(
        sms, "send_code", lambda mobile, code: asked.append(1) or lose_the_answer(mobile, code)
    ):
        for number in range(60):
            with contextlib.suppress(services.RateLimited):
                services.request_login_code(at(rf), f"0912000{number:04d}")
    assert len(asked) == 40
    assert ratelimit.remaining(ratelimit.OTP_REQUESTS_PER_IP_DAILY, IP) == 10


def test_refused_sends_between_accepted_ones_add_no_message_to_the_hour(rf):
    with time_machine.travel("2026-11-03 10:00:00", tick=False) as clock:
        for _ in range(5):
            with patch.object(sms, "send_code", refuse), pytest.raises(services.CodeNotSent):
                services.request_login_code(at(rf), PHONE)
            clock.shift(2 * 60)
            services.request_login_code(at(rf), PHONE)
            clock.shift(2 * 60)
        with pytest.raises(services.RateLimited, match="فقط ۵ بار"):
            services.request_login_code(at(rf), PHONE)
    assert len(sms.outbox) == 5


def test_a_network_gets_only_so_many_refused_sends_back(rf, monkeypatch):
    asked = []
    monkeypatch.setattr(
        sms, "send_code", lambda mobile, code: asked.append(1) or refuse(mobile, code)
    )
    for number in range(60):
        with pytest.raises((services.CodeNotSent, services.RateLimited)):
            services.request_login_code(at(rf), f"0912000{number:04d}")
    assert len(asked) == 40


def test_the_daily_budget_is_per_number_not_reset_on_login_and_expires(client, rf):
    User.objects.create_user(phone=PHONE)
    browser = rf_request(client, rf)
    with time_machine.travel("2026-11-03 10:00:00", tick=False) as clock:
        for index in range(10):
            if index:
                clock.shift(13 * 60)
            spelling = "+98 912 444 5566" if index % 2 else PHONE
            services.request_login_code(browser, spelling)
        assert ratelimit.remaining(ratelimit.OTP_REQUESTS_PER_PHONE_DAILY, PHONE) == 0
        assert services.complete_code_login(browser, PHONE, sms_code()) is not None
        with pytest.raises(
            services.RateLimited, match="برای این شماره در ۲۴ ساعت فقط ۱۰ بار کد ورود پیامک می‌کنیم"
        ):
            services.request_login_code(at(rf), PHONE)
        clock.shift(86400 - 9 * 13 * 60)
        services.request_login_code(at(rf), PHONE)
        assert ratelimit.remaining(ratelimit.OTP_REQUESTS_PER_PHONE_DAILY, PHONE) == 9


def rf_request(client, rf):
    request = rf.post("/")
    request.session = client.session
    request.user = User.objects.get(phone=PHONE)
    return request


def test_twenty_daily_ip_sends_across_numbers_then_expiry(rf):
    with time_machine.travel("2026-11-03 10:00:00", tick=False) as clock:
        for index in range(20):
            services.request_login_code(at(rf), f"0912000{index:04d}")
            clock.shift(901)
        with pytest.raises(services.RateLimited, match="پیامک ورود برای این شبکه"):
            services.request_login_code(at(rf), PHONE)
        clock.shift(86400 - 18020)
        services.request_login_code(at(rf), PHONE)
        assert ratelimit.remaining(ratelimit.OTP_REQUESTS_PER_IP_DAILY, IP) == 19


def test_daily_overshoot_after_acceptance_does_not_refuse_the_sent_code(rf, monkeypatch):
    original = sms.send_code

    def concurrent(*args, **kwargs):
        for limit, subject in budgets()[:2]:
            for _ in range(limit.times):
                ratelimit.hit(limit, subject)
        original(*args, **kwargs)

    monkeypatch.setattr(sms, "send_code", concurrent)
    browser = at(rf)
    assert services.request_login_code(browser, PHONE).channel == "sms"
    assert len(sms.outbox) == 1
    assert otp.verify(services.code_subject(browser, PHONE), sms_code())
