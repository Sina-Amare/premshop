"""The account's email is saved by a code sent to it (ADR-0031, amended 2027-01-01)."""

import re

import pytest
import time_machine
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts import services
from apps.accounts.models import User
from apps.core import email_log

pytestmark = pytest.mark.django_db
OLD, NEW = "old.buyer@gmail.com", "new.buyer@gmail.com"


@pytest.fixture(autouse=True)
def mail_allowance(settings):
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-15"
    settings.EMAIL_QUOTA_STARTING_USAGE = "0"


@pytest.fixture
def user():
    return User.objects.create_user(phone="09120000081", email=OLD, email_confirmed=True)


@pytest.fixture
def client(client, user):
    client.force_login(user)
    return client


def ask(client, email=NEW, **headers):
    return client.post(reverse("account"), {"email": email}, **headers).content.decode()


def code_sent() -> str:
    return re.match(r"\d{6}", mail.outbox[-1].subject)[0]


def enter(client, code):
    return client.post(
        reverse("account-email-confirm"), {"code": code}, headers={"accept": "application/json"}
    )


def saved(user) -> tuple[str, bool]:
    return User.objects.values_list("email", "email_confirmed").get(pk=user.pk)


def page(client) -> str:
    return client.get(reverse("account")).content.decode()


def wrong(code: str) -> str:
    return "000000" if code != "000000" else "111111"


def test_an_address_is_saved_by_the_code_sent_to_it_and_not_before(client, user):
    ask(client)

    assert [message.to for message in mail.outbox] == [[NEW]]
    assert saved(user) == (OLD, True)
    assert NEW in page(client)

    answer = enter(client, code_sent())

    assert answer.json() == {"ok": True, "next": reverse("account") + "#account-email"}
    assert saved(user) == (NEW, True)
    assert "ایمیل تأیید و ذخیره شد." in page(client)
    # Used once.
    assert enter(client, code_sent()).status_code == 400


def test_a_wrong_code_saves_nothing_and_the_fifth_ends_the_code(client, user):
    ask(client)
    code = code_sent()

    for _ in range(4):
        assert enter(client, wrong(code)).json()["error"] == services.EMAIL_CODE_WRONG
    assert "۵ بار اشتباه" in enter(client, wrong(code)).json()["error"]

    assert enter(client, code).status_code == 400
    assert saved(user) == (OLD, True)


def test_without_a_script_a_wrong_code_is_said_on_the_page(client, user):
    ask(client)

    body = client.post(
        reverse("account-email-confirm"), {"code": wrong(code_sent())}, follow=True
    ).content.decode()

    assert services.EMAIL_CODE_WRONG in body and 'name="code"' in body


def test_a_code_sent_to_one_address_never_confirms_another(client, user):
    """Or a customer could name an address they cannot read after proving one they can."""
    with time_machine.travel(timezone.now(), tick=False) as clock:
        client.force_login(user)
        ask(client, "mine@gmail.com")
        mine = code_sent()
        clock.shift(61)
        ask(client, "stranger@gmail.com")
        if code_sent() != mine:
            assert enter(client, mine).status_code == 400

    assert saved(user) == (OLD, True)


def test_a_code_works_only_in_the_browser_that_asked_for_it(client, user):
    ask(client)
    other = Client()
    other.force_login(user)

    assert enter(other, code_sent()).status_code == 400
    assert saved(user) == (OLD, True)


def test_a_code_ends_after_ten_minutes_and_the_page_offers_the_form_again(client, user):
    with time_machine.travel(timezone.now(), tick=False) as clock:
        client.force_login(user)
        ask(client)
        clock.shift(10 * 60 + 1)

        assert enter(client, code_sent()).status_code == 400
        assert 'name="code"' not in page(client)
    assert saved(user) == (OLD, True)


def test_a_change_made_in_another_browser_meanwhile_is_kept(client, user):
    """The code may be entered when the sign-in is no longer fresh, so it replaces only the
    address it was asked against."""
    ask(client)
    User.objects.filter(pk=user.pk).update(email="third@gmail.com")

    assert "همین حالا عوض شد" in enter(client, code_sent()).json()["error"]
    assert saved(user) == ("third@gmail.com", True)


def test_checkout_saving_the_same_address_meanwhile_does_not_spoil_the_code(client, user):
    ask(client)
    User.objects.filter(pk=user.pk).update(email=NEW, email_confirmed=False)

    assert enter(client, code_sent()).json()["ok"] is True
    assert saved(user) == (NEW, True)


def test_an_address_from_checkout_is_confirmed_without_a_new_sign_in(client, user):
    User.objects.filter(pk=user.pk).update(email_confirmed=False)
    with time_machine.travel(timezone.now(), tick=False) as clock:
        client.force_login(user)
        clock.shift(60 * 60)
        assert "تأیید نشده" in page(client)
        ask(client, OLD)
        enter(client, code_sent())

        assert saved(user) == (OLD, True)
        assert "تأیید نشده" not in page(client)


def test_a_code_that_cannot_go_to_the_saved_address_does_not_call_the_address_wrong(client, user):
    User.objects.filter(pk=user.pk).update(email_confirmed=False)
    ask(client, OLD)
    client.post(reverse("account"), {"cancel": "1"})

    body = ask(client, OLD)

    assert "در هر دقیقه فقط یک کد" in body
    assert 'aria-invalid="true"' not in body and '<details id="email-edit">' in body


def test_the_address_the_account_already_has_gets_no_second_code(client):
    assert "همین ایمیل در حسابتان ثبت شده است." in ask(client, OLD)
    assert not mail.outbox


def test_cancelling_and_removing_leave_no_code_to_enter(client, user):
    ask(client)
    client.post(reverse("account"), {"cancel": "1"})
    assert enter(client, code_sent()).status_code == 400
    assert saved(user) == (OLD, True)

    client.post(reverse("account"), {"remove": "1"})
    assert saved(user) == ("", False)
    assert enter(client, code_sent()).status_code == 400


def test_an_empty_field_removes_nothing(client, user):
    assert "ایمیل Gmail خود را وارد کنید." in ask(client, "")
    assert saved(user) == (OLD, True)


# --- Nobody floods an inbox or spends the shop's mail --------------------------


def test_one_account_gets_one_code_a_minute_and_five_a_day(client, user):
    with time_machine.travel(timezone.now(), tick=False) as clock:
        client.force_login(user)
        ask(client)
        assert "در هر دقیقه فقط یک کد" in ask(client)
        for number in range(4):
            clock.shift(61)
            ask(client, f"buyer{number}@gmail.com")
        assert len(mail.outbox) == 5

        clock.shift(61)
        assert "در ۲۴ ساعت فقط ۵ بار" in ask(client)
        assert len(mail.outbox) == 5

        clock.shift(24 * 60 * 60)
        client.force_login(user)
        ask(client)
        assert len(mail.outbox) == 6


def test_one_address_gets_ten_codes_a_day_from_all_accounts_together():
    for number in range(11):
        customer = Client()
        customer.force_login(User.objects.create_user(phone=f"0912000{number:04}"))
        body = ask(customer, "victim@gmail.com", REMOTE_ADDR=f"203.0.113.{number}")

    assert len(mail.outbox) == 10
    assert "برای این ایمیل تا ۲۴ ساعت دیگر" in body


def test_one_network_gets_ten_codes_an_hour():
    for number in range(11):
        customer = Client()
        customer.force_login(User.objects.create_user(phone=f"0912000{number:04}"))
        body = ask(customer, f"buyer{number}@gmail.com")

    assert len(mail.outbox) == 10
    assert "از این شبکه تا یک ساعت دیگر" in body


def test_every_spelling_of_one_gmail_inbox_shares_its_ten():
    spellings = ["victim", "v.ictim", "vic.tim", "victim+a", '"victim"', r'"vi\ctim"']
    for number in range(12):
        customer = Client()
        customer.force_login(User.objects.create_user(phone=f"0912000{number:04}"))
        address = f"{spellings[number % 6]}@gmail.com"
        ask(customer, address, REMOTE_ADDR=f"203.0.113.{number}")

    assert len(mail.outbox) == 10


@pytest.mark.parametrize("budget", ["EMAIL_CODES_DAILY_BUDGET", "EMAIL_CODES_MONTHLY_BUDGET"])
def test_many_accounts_together_leave_the_mail_paid_orders_need(client, monkeypatch, budget):
    limits = services.ratelimit
    monkeypatch.setattr(limits, budget, limits.Limit(f"test:{budget}", times=1, seconds=3600))
    other = Client()
    other.force_login(User.objects.create_user(phone="09120000099"))
    ask(other, "first@gmail.com")

    assert "فعلاً نمی‌توانیم کد بفرستیم." in ask(client)
    assert len(mail.outbox) == 1


def test_the_shops_share_leaves_paid_orders_their_part():
    ordinary_day = email_log.DAILY_LIMIT - email_log.DAILY_RESERVE
    ordinary_month = email_log.MONTHLY_LIMIT - email_log.MONTHLY_RESERVE
    codes_day = services.ratelimit.EMAIL_CODES_DAILY_BUDGET.times
    codes_month = services.ratelimit.EMAIL_CODES_MONTHLY_BUDGET.times

    assert codes_day + email_log.DAILY_UNPAID < ordinary_day
    # Two of these 30-day windows can fall in one month of the mail allowance.
    assert 2 * codes_month + email_log.MONTHLY_UNPAID < ordinary_month


def test_requests_that_arrive_together_cannot_pass_a_limit(client, monkeypatch):
    """Each sees room left, and the count decides."""
    monkeypatch.setattr(services.ratelimit, "remaining", lambda *args: 1)
    for _ in range(10):
        services.ratelimit.hit(services.ratelimit.EMAIL_CODES_PER_ADDRESS, "newbuyer")

    assert "برای این ایمیل تا ۲۴ ساعت دیگر" in ask(client)
    assert not mail.outbox


def test_these_codes_stay_out_of_the_reserve_for_delivery_codes_and_alerts():
    assert "account_email" not in email_log.PROTECTED


@pytest.mark.parametrize(("uncertain", "left"), [(False, 5), (True, 4)])
def test_a_send_that_failed_is_told_and_counts_only_when_it_may_have_gone(
    client, user, monkeypatch, uncertain, left
):
    def broken(*args, **kwargs):
        error = ConnectionError(f"no answer for {NEW}")
        error.uncertain = uncertain
        raise error

    monkeypatch.setattr(services, "send_templated_email", broken)

    assert "ارسال کد ناموفق بود." in ask(client)
    assert 'name="code"' not in page(client)
    limit = services.ratelimit.EMAIL_CODES_PER_ACCOUNT
    assert services.ratelimit.remaining(limit, str(user.pk)) == left
