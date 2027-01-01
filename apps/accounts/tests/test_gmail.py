import pytest
from django.core import mail
from django.core.exceptions import ValidationError
from django.urls import reverse

from apps.accounts import otp
from apps.accounts.forms import CodeForm
from apps.accounts.models import User


@pytest.mark.parametrize(
    ("address", "expected"),
    [(" Name+Tag@GmAiL.CoM ", "name+tag@gmail.com"), ("", "")],
)
def test_gm_accepts_gmail_and_optional_blank(address, expected):
    assert otp.normalize_gmail(address) == expected


@pytest.mark.parametrize(
    "address",
    [
        "missing-at",
        "@gmail.com",
        "name@googlemail.com",
        "name@gmail.co",
        "name@gmail.com.evil.com",
        "name@xn--gmal-51d.com",
        "name@gmaіl.com",
        "name@gmail.com.",
        "a" * 245 + "@gmail.com",
    ],
)
def test_gm_rejects_invalid_or_non_gmail_addresses(address):
    with pytest.raises(ValidationError) as invalid:
        otp.normalize_gmail(address)
    assert invalid.value.messages == ["ایمیل Gmail را کامل و به شکل name@gmail.com وارد کنید."]


def test_gm_rejects_blank_when_address_is_required():
    with pytest.raises(ValidationError):
        otp.normalize_gmail("", required=True)


def test_an_address_typed_in_persian_digits_reads_as_its_ascii_spelling():
    assert otp.normalize_gmail(" Verify۱۲۳@Gmail.com ") == "verify123@gmail.com"


def test_marks_nobody_can_see_are_dropped_from_a_pasted_address_and_code():
    assert otp.normalize_gmail("\u200fverify@gmail.com \u200e") == "verify@gmail.com"
    form = CodeForm({"code": "\u2068۱۲۳۴۵۶\u2069"})
    assert form.is_valid() and form.cleaned_data["code"] == "123456"


@pytest.mark.django_db
def test_the_account_page_reads_an_address_typed_in_persian_digits_without_javascript(
    client, settings
):
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-15"
    user = User.objects.create_user(phone="09120000061")
    client.force_login(user)

    response = client.post(reverse("account"), {"email": "verify۱۲۳@gmail.com"})

    assert response.status_code == 302
    assert mail.outbox[0].to == ["verify123@gmail.com"]


@pytest.mark.django_db
def test_removing_an_email_that_is_not_there_claims_no_removal(client):
    user = User.objects.create_user(phone="09120000062")
    client.force_login(user)

    body = client.post(reverse("account"), {"remove": "1"}, follow=True).content.decode()

    assert "ایمیل حذف شد." not in body
