"""The code-entry page after the S2 review: six cells, a countdown, resend.

The cells are JavaScript; what the server owes them is a JSON answer on the same
view, an expiry it can count down to, and a resend route. Those three are what
these tests pin. The single hidden field the cells write into is the same field
test_auth.py has always posted to, so nothing there changed.
"""

from __future__ import annotations

import re
import time
from urllib.parse import urlencode

import pytest
import time_machine
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.accounts import otp, services
from apps.accounts.models import User
from apps.accounts.tests.test_auth import PASSWORD, code_from
from apps.accounts.views import PENDING_EXPIRES_KEY, PENDING_PHONE_KEY, RESEND_COOLDOWN_SECONDS
from apps.core import ratelimit, sms
from apps.core.formatting import to_persian_digits

pytestmark = pytest.mark.django_db

JSON = {"HTTP_ACCEPT": "application/json"}


@pytest.fixture
def user():
    return User.objects.create_user(
        "customer@example.test", PASSWORD, phone="09121112233", is_verified=True
    )


@pytest.fixture
def waiting(client, user):
    """A client that has asked for a code and is on the entry page."""
    client.post(reverse("login-code"), {"phone": user.phone})
    return client


# --- The expiry the page counts down to ------------------------------------


def test_requesting_a_code_records_when_it_expires(waiting):
    expires_at = waiting.session[PENDING_EXPIRES_KEY]

    assert abs(expires_at - (time.time() + otp.CODE_TTL_SECONDS)) < 5


def test_the_page_carries_the_expiry_and_the_cooldown(waiting):
    response = waiting.get(reverse("login-code-verify"))
    body = response.content.decode()

    left = int(re.search(r'data-expires-in="(\d+)"', body).group(1))
    assert 0 < left <= otp.CODE_TTL_SECONDS, "seconds remaining, not an absolute time"
    cooldown = int(re.search(r'data-resend-cooldown="(\d+)"', body).group(1))
    assert 0 < cooldown <= RESEND_COOLDOWN_SECONDS
    assert reverse("login-code-resend") in body


def test_the_plain_input_is_still_there_for_a_browser_without_javascript(waiting):
    """Progressive enhancement: the cells are an enhancement of a field that
    works on its own. If this disappears, a JS-off customer has no way in."""
    body = waiting.get(reverse("login-code-verify")).content.decode()

    assert 'name="code"' in body
    assert body.count('class="otp__cell"') == otp.CODE_LENGTH


# --- The JSON answer the cells submit for ----------------------------------


def test_a_correct_code_answers_json_with_where_to_go(waiting, user):
    code = code_from(sms.outbox[0])

    response = waiting.post(reverse("login-code-verify"), {"code": code}, **JSON)

    assert response.status_code == 200
    assert response.json() == {"ok": True, "next": reverse("account")}
    assert waiting.session["_auth_user_id"] == str(user.pk)
    assert PENDING_EXPIRES_KEY not in waiting.session, "the countdown must die with the code"


def test_a_wrong_code_answers_json_without_leaving_the_page(waiting):
    response = waiting.post(reverse("login-code-verify"), {"code": "000000"}, **JSON)

    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is False
    assert data["error"]
    assert "_auth_user_id" not in waiting.session


def test_a_malformed_code_answers_json_with_the_form_error(waiting):
    response = waiting.post(reverse("login-code-verify"), {"code": "12"}, **JSON)

    answer = response.json()
    # A malformed code is not a guess: the clock keeps running.
    assert answer.pop("expires_in") > 0
    assert answer == {"ok": False, "error": "کد باید ۶ رقم باشد."}


def test_too_many_guesses_answer_429_in_json(waiting):
    for _ in range(ratelimit.CODE_ATTEMPTS_PER_PHONE.times):
        waiting.post(reverse("login-code-verify"), {"code": "000000"}, **JSON)

    response = waiting.post(reverse("login-code-verify"), {"code": "000000"}, **JSON)

    assert response.status_code == 429
    assert response.json()["ok"] is False
    assert (
        response.json()["error"]
        == "با این شماره در ۱۵ دقیقه فقط ۱۰ بار می‌توانید برای ورود تلاش کنید. "
        "تا ۱۵ دقیقه صبر کنید و دوباره امتحان کنید."
    )


def test_without_the_accept_header_the_view_still_answers_html(waiting):
    """The same view serves both; a browser with JS off must get a page, not JSON."""
    response = waiting.post(reverse("login-code-verify"), {"code": "000000"})

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/html")


# --- Resend ----------------------------------------------------------------


def test_resend_replaces_the_code_and_restarts_the_clock(waiting, user):
    first_code = code_from(sms.outbox[0])
    first_expiry = waiting.session[PENDING_EXPIRES_KEY]
    ratelimit.reset(ratelimit.OTP_REQUESTS_PER_PHONE_COOLDOWN, user.phone)

    response = waiting.post(reverse("login-code-resend"), **JSON)

    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["cooldown"] == RESEND_COOLDOWN_SECONDS
    assert 0 < data["expires_in"] <= otp.CODE_TTL_SECONDS
    assert waiting.session[PENDING_EXPIRES_KEY] >= first_expiry
    assert len(sms.outbox) == 2
    second_code = code_from(sms.outbox[1])

    subject = services.code_subject(waiting, user.phone)
    assert not otp.verify(subject, first_code), "the old code must be dead"
    assert otp.verify(subject, second_code), "the new one must work"


def test_resend_is_rate_limited_like_a_first_request(waiting):
    """The button's cooldown is a courtesy in the browser; this is the defence."""
    for _ in range(ratelimit.OTP_REQUESTS_PER_PHONE_COOLDOWN.times - 1):
        waiting.post(reverse("login-code-resend"), **JSON)
    sent_before = len(sms.outbox)

    response = waiting.post(reverse("login-code-resend"), **JSON)

    assert response.status_code == 429
    assert len(sms.outbox) == sent_before


def test_resend_without_a_pending_address_is_refused(client):
    response = client.post(reverse("login-code-resend"), **JSON)

    assert response.status_code == 400
    assert response.json()["ok"] is False


def test_resend_refuses_get(waiting):
    assert waiting.get(reverse("login-code-resend")).status_code == 405


# --- Without JavaScript, and with the wrong address -------------------------


def test_resend_is_a_form_a_browser_can_submit_on_its_own(waiting):
    """It was a disabled type=button outside any form, enabled only by script:
    with JavaScript off there was no way to ask for a second code."""
    body = waiting.get(reverse("login-code-verify")).content.decode()

    form = re.search(r"<form[^>]*>(?:(?!</form>).)*?id=\"resend\".*?</form>", body, re.S)
    assert form, "the resend button is not inside a form"
    assert f'action="{reverse("login-code-resend")}"' in form.group(0)
    assert 'method="post"' in form.group(0)
    button = re.search(r"<button[^>]*id=\"resend\"[^>]*>", form.group(0)).group(0)
    assert 'type="submit"' in button
    assert "disabled" not in button


def test_a_plain_resend_comes_back_to_the_page_with_a_new_code(waiting, user):
    ratelimit.reset(ratelimit.OTP_REQUESTS_PER_PHONE_COOLDOWN, user.phone)
    response = waiting.post(reverse("login-code-resend"))

    assert response.status_code == 302
    assert response["Location"] == reverse("login-code-verify")
    assert len(sms.outbox) == 2
    body = waiting.get(response["Location"]).content.decode()
    assert ">کد جدید را برایتان پیامک کردیم.</span>" in body
    assert otp.verify(services.code_subject(waiting, user.phone), code_from(sms.outbox[1]))


def test_a_refused_plain_resend_says_why_and_sends_nothing(waiting):
    for _ in range(ratelimit.OTP_REQUESTS_PER_PHONE_COOLDOWN.times - 1):
        waiting.post(reverse("login-code-resend"))
    sent_before = len(sms.outbox)

    response = waiting.post(reverse("login-code-resend"), follow=True)

    assert len(sms.outbox) == sent_before
    assert response.redirect_chain[-1][0] == reverse("login-code-verify")
    assert services.CODE_COOLDOWN in response.content.decode()


def test_a_plain_resend_after_the_page_ran_out_starts_again(client):
    response = client.post(reverse("login-code-resend"), follow=True)

    assert response.redirect_chain[-1][0] == reverse("login-code")
    # Printed on the number page, so it names the page that ran out.
    assert "شماره‌ی موبایلتان را دوباره وارد کنید." in response.content.decode()


def test_a_mistyped_number_can_be_corrected_without_retyping_it(waiting, user):
    """The page named the number and offered no way back from it; Back could
    land on the browser's «Confirm form resubmission» page."""
    body = waiting.get(reverse("login-code-verify")).content.decode()

    assert "کد نرسید؟ شماره موبایلتان را بررسی کنید." in body
    assert f'href="{reverse("login-code")}?next=' in body
    assert f'value="{user.phone}"' in waiting.get(reverse("login-code")).content.decode()


def test_returning_to_code_entry_keeps_the_original_code_and_timers(client, user):
    start = reverse("login-code")
    verify = reverse("login-code-verify")
    with time_machine.travel("2026-11-29 09:00:00", tick=False) as clock:
        client.post(start, {"phone": user.phone})
        original_code = code_from(sms.outbox[-1])
        clock.shift(30)
        client.get(start)
        response = client.post(start, {"phone": "+98 912 111 2233"})
        assert response.headers["Location"] == verify
        page = client.get(verify)
        assert page.context["expires_in"] == 570
        assert page.context["resend_cooldown"] == 90
        assert client.post(verify, {"code": original_code}).url == reverse("account")
    assert len(sms.outbox) == 1


def test_checkout_resume_uses_session_even_if_the_cached_code_disappeared(client, user):
    start = reverse("login-code")
    fields = {"phone": user.phone, "next": reverse("checkout")}
    with time_machine.travel("2026-11-29 09:00:00", tick=False) as clock:
        client.post(start, fields, **JSON)
        cache.delete(otp._key(services.code_subject(client, user.phone)))
        clock.shift(121)
        response = client.post(start, fields, **JSON)
        assert response.json() == {
            "ok": True,
            "expires_in": 479,
            "cooldown": 0,
            "channel": "sms",
            "phone": to_persian_digits(user.phone),
        }
        clock.shift(479)
        response = client.post(start, fields, **JSON)
        assert response.json()["expires_in"] == otp.CODE_TTL_SECONDS
    assert len(sms.outbox) == 2


# --- The number on the way in, and the account page's email ------------------


@pytest.mark.parametrize(
    "typed, stored",
    [
        ("09123456789", "09123456789"),
        ("۰۹۱۲۳۴۵۶۷۸۹", "09123456789"),
        ("٠٩١٢٣٤٥٦٧٨٩", "09123456789"),
        ("+98 912 345 6789", "09123456789"),
        ("0098 912 345 6789", "09123456789"),
        ("0912-345-6789", "09123456789"),
        ("(0912) 345 6789", "09123456789"),
        # Copied from a contact card or a chat on a right-to-left phone, a
        # number arrives wrapped in invisible direction marks.
        ("\u202a+98 912 345 6789\u202c", "09123456789"),
        ("\u200e09123456789", "09123456789"),
        ("09123456789\u200f", "09123456789"),
        ("\u202a+98 (912) 345-67-89\u202c", "09123456789"),
    ],
)
def test_the_number_is_normalised_on_the_way_in(client, typed, stored):
    client.post(reverse("login-code"), {"phone": typed})

    assert client.session[PENDING_PHONE_KEY] == stored
    assert sms.outbox[-1][0] == stored


@pytest.mark.parametrize(
    "typed",
    [
        "abc",
        "0912abc3456789",
        "0912345678²",
        "02122334455",
        "",
        "09888888888",
        "09512345678",
        "09612345678",
        "09712345678",
        "09061234567",
        "09241234567",
        "09421234567",
        "09971234567",
        "+98 988 888 8888",
    ],
)
def test_anything_but_an_iranian_mobile_is_refused_before_anything_is_sent(client, typed):
    """Letters used to be dropped in silence, and a superscript two passed
    str.isdigit(); a landline is a number no code can reach."""
    response = client.post(reverse("login-code"), {"phone": typed})

    assert "شماره‌ی موبایل" in response.content.decode()
    assert PENDING_PHONE_KEY not in client.session
    assert not sms.outbox


def test_emptying_the_email_removes_it_and_says_so(client, user):
    """An empty field is the one way to remove the address on purpose, and the
    message names what happened rather than calling it a save."""
    client.force_login(user)

    body = client.post(reverse("account"), {"email": ""}, follow=True).content.decode()

    user.refresh_from_db()
    assert user.email == ""
    assert "ایمیل حذف شد." in body


def test_a_rejected_email_paints_one_field_and_nothing_else(client, user):
    """The account page holds one field, so exactly one field is marked."""
    client.force_login(user)

    body = client.post(reverse("account"), {"email": "nope"}).content.decode()

    assert body.count("field__error") == 1


@pytest.mark.parametrize(
    ("typed", "said"),
    [("taker@gmail.com", "ایمیل جدیدتان ذخیره نشد."), ("", "ایمیلتان حذف نشد.")],
)
def test_a_session_signed_in_long_ago_signs_in_again_before_it_changes_the_email(
    client, user, typed, said
):
    """Checkout sends an order's delivery code to the account's email: a session left open
    on a shared phone must not point that code at the next holder's inbox. Nor may it leave
    the account with no address: the next order's address would become the account's."""
    before = user.email
    with time_machine.travel(timezone.now(), tick=False) as clock:
        client.force_login(user)
        clock.shift(11 * 60)
        response = client.post(reverse("account"), {"email": typed}, follow=True)

    user.refresh_from_db()
    assert user.email == before
    assert "_auth_user_id" not in client.session
    assert response.redirect_chain[0][0] == (
        reverse("login-code") + "?" + urlencode({"next": reverse("account")})
    )
    assert said in response.content.decode()


def test_a_fresh_sign_in_changes_the_email_at_once(client, user):
    with time_machine.travel(timezone.now(), tick=False) as clock:
        client.force_login(user)
        clock.shift(9 * 60)
        client.post(reverse("account"), {"email": "newbuyer@gmail.com"})

    user.refresh_from_db()
    assert user.email == "newbuyer@gmail.com"


# --- The header ------------------------------------------------------------


def test_the_header_account_link_goes_to_login_when_signed_out(client):
    body = client.get(reverse("login-code")).content.decode()

    assert f'class="v-account" href="{reverse("login-code")}"' in body
    # Labelled, not a bare pictogram: a first-time visitor has to be able to
    # see where signing up happens without decoding a glyph.
    assert "ورود | ثبت‌نام" in body


def test_the_header_account_link_goes_to_the_account_when_signed_in(client, user):
    client.force_login(user)

    body = client.get(reverse("account")).content.decode()

    assert f'class="v-account" href="{reverse("account")}"' in body
    assert "ورود یا ثبت‌نام" not in body


# --- The account dashboard ---------------------------------------------------


@pytest.mark.parametrize(
    ("name", "heading"),
    [("account", "اطلاعات حساب"), ("order-list", "سفارش‌ها")],
)
def test_every_dashboard_section_has_its_own_page(client, user, name, heading):
    client.force_login(user)

    response = client.get(reverse(name))

    assert response.status_code == 200
    assert heading in response.content.decode()


@pytest.mark.parametrize("name", ["account", "order-list"])
def test_an_account_page_has_one_main_landmark(client, user, name):
    """The section used a <main> inside the page's own <main>: two landmarks,
    invalid nesting, and an ambiguous «jump to content»."""
    client.force_login(user)

    assert client.get(reverse(name)).content.decode().count("<main") == 1


def test_the_old_profile_address_still_goes_somewhere(client, user):
    """The two account pages merged on 2026-10-14. The address was live, and a
    404 on a page someone bookmarked is a worse answer than the page they
    wanted — so it redirects rather than disappearing."""
    client.force_login(user)

    response = client.get(reverse("account-profile"))

    assert response.status_code == 302
    assert response["Location"] == reverse("account")


@pytest.mark.parametrize("name", ["account", "order-list"])
def test_a_dashboard_section_requires_a_session(client, name):
    assert client.get(reverse(name)).status_code == 302


def test_one_fact_lives_in_one_place(client, user):
    """A fact printed on one page and edited on another leaves no way to tell
    which is authoritative. The email appears once: in the field that edits it."""
    client.force_login(user)

    body = client.get(reverse("account")).content.decode()

    assert body.count(user.email) == 1, "the email is rendered more than once"
    assert f'value="{user.email}"' in body, "and the one place is the field that edits it"


def test_the_navigation_marks_exactly_one_current_section(client, user):
    from apps.catalog.models import Category, Product

    # With a department in the header the shop nav renders too, which is where
    # a second aria-current can hide: «همه‌ی محصولات» lit up on every page that
    # was not a category, including this one.
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    Product.objects.create(
        category=category,
        name="ChatGPT Plus",
        slug="chatgpt-plus",
        delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT,
        delivery_hours=12,
        status=Product.Status.ACTIVE,
    )
    client.force_login(user)

    body = client.get(reverse("account")).content.decode()
    # The trail marks the page it is on in its own landmark, apart from the sections.
    sections = re.sub(r'<nav class="crumbs".*?</nav>', "", body, flags=re.S)

    assert sections.count('aria-current="page"') == 1
    assert f'href="{reverse("account")}" aria-current="page"' in sections


def test_the_dashboard_does_not_advertise_what_is_not_built(client, user):
    """Orders arrive at S4b and subscriptions at S9. A menu entry that leads
    nowhere on a shop that already takes money reads as an unfinished shop."""
    client.force_login(user)

    body = client.get(reverse("account")).content.decode()

    for unbuilt in ["سفارش‌های من", "اشتراک‌های من", "تیکت", "کیف پول", "به‌زودی"]:
        assert unbuilt not in body, unbuilt


def test_the_dashboard_does_not_score_the_customer_against_things_they_cannot_do(client, user):
    """A completeness meter was designed and cut. Of the four things such a
    meter would count, email-verified is true for every account from birth
    (services.py: the code proved the mailbox) and Telegram linking is S8 with
    no view behind it — so the bar would sit at ۲ از ۴ forever with two dead
    actions under it. A progress meter nobody can finish is a chore the shop
    invented for its customer, on the one page where it should be answering
    questions instead."""
    client.force_login(user)

    body = client.get(reverse("account")).content.decode()

    for invented in ["از ۴", "تکمیل حساب", "تلگرام شما", "درصد"]:
        assert invented not in body, invented


def test_the_dashboard_does_not_report_the_current_session_as_the_last_one(client, user):
    """Django writes last_login at the moment of login, so «آخرین ورود» on
    this page would always read «لحظاتی پیش» — and everyone who has met that
    label on a bank site reads it as the *previous* session. Showing it needs
    a second timestamp the model does not have."""
    client.force_login(user)

    body = client.get(reverse("account")).content.decode()

    assert "آخرین ورود" not in body


def test_the_dashboard_names_one_next_step_at_a_time(client, user):
    """A list of three optional chores teaches the customer to ignore the
    page. The shop picks the single most useful thing that is actually
    missing, and when nothing is missing it says so instead of inventing."""
    client.force_login(user)
    assert user.has_usable_password()

    body = client.get(reverse("account")).content.decode()

    # Nothing to prompt: the phone is an ordinary editable field rather than a
    # chore to nag about.
    assert 'class="acct__next"' not in body
