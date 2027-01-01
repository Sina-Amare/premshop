"""Forms are the trust boundary: everything arriving from a browser lands here."""

from __future__ import annotations

from typing import Any, cast

from django import forms
from django.conf import settings

from apps.accounts import otp
from apps.accounts.validators import _MOBILE_FORMAT, normalize_mobile_phone


class ChannelForm(forms.Form):
    channel = forms.ChoiceField(
        label="روش دریافت کد",
        choices=[("sms", "پیامک"), ("telegram", "تلگرام")],
        initial="sms",
        required=False,
        widget=forms.RadioSelect,
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not settings.TELEGRAM_BOT_TOKEN:
            # A blank token switches Telegram off: SMS is the one way, so nothing is offered
            # to choose, and a posted "telegram" is an invalid choice.
            cast(forms.ChoiceField, self.fields["channel"]).choices = [("sms", "پیامک")]
            self.fields["channel"].widget = forms.HiddenInput()

    def clean_channel(self) -> str:
        return str(self.cleaned_data["channel"] or "sms")


class PhoneForm(ChannelForm):
    """An Iranian mobile number only, in the eleven-digit
    09 form: Persian or Arabic digits, +98 or 0098, spaces, dashes and brackets are
    accepted on the way in and never kept."""

    phone = forms.CharField(
        label="شماره‌ی موبایل",
        # Room for what normalize_mobile_phone strips.
        max_length=32,
        # A raw post past the browser's maxlength gets the number's rule, not a character count.
        error_messages={"required": "شماره‌ی موبایل را وارد کنید.", "max_length": _MOBILE_FORMAT},
        widget=forms.TextInput(
            attrs={
                "class": "field__input",
                "type": "tel",
                "inputmode": "tel",
                "autocomplete": "tel",
                "dir": "ltr",
                "data-format": "phone",
            }
        ),
    )

    def clean_phone(self) -> str:
        phone = normalize_mobile_phone(self.cleaned_data["phone"])
        if not phone:
            raise forms.ValidationError("شماره‌ی موبایل را وارد کنید.")
        return phone


class CodeForm(forms.Form):
    code = forms.CharField(
        label="کد ورود",
        error_messages={"required": "کد را وارد کنید."},
        widget=forms.TextInput(
            attrs={
                "class": "field__input field__input--code",
                "autocomplete": "one-time-code",
                "inputmode": "numeric",
                "dir": "ltr",
                "maxlength": "6",
                "data-format": "digits",
            }
        ),
    )

    def clean_code(self) -> str:
        """Persian digits to ASCII before anything compares them.

        A customer copying a code exactly as a page showed it, in Persian digits,
        would otherwise be told, correctly and uselessly, that it is wrong.
        Normalising in the FORM rather than the view means every entry point gets
        it — the sign-in page, checkout's inline sign-in, the Telegram bot.
        """
        value = otp.normalize_digits(self.cleaned_data["code"])
        if not (value.isdigit() and len(value) == otp.CODE_LENGTH):
            raise forms.ValidationError("کد باید ۶ رقم باشد.")
        return value


class EmailField(forms.EmailField):
    """Persian digits to ASCII before the address is validated, as the page's script does,
    so a browser without it is not told a correct address is malformed."""

    def to_python(self, value: Any) -> str:
        return str(super().to_python(otp.normalize_digits(value or "")))


class ProfileForm(forms.Form):
    """The part of the account a customer edits: the email order mail goes to.

    An account may have none, and it is only a mail address: the phone is the way in,
    changed through support, so nothing here can move the account to someone else.
    """

    email = EmailField(
        label="ایمیل (اختیاری)",
        max_length=254,
        help_text=(
            "فقط ایمیل Gmail را می‌پذیریم. رسید و اطلاعات سفارش‌های بعدی به ایمیل شما ارسال می‌شود."
        ),
        error_messages={"invalid": otp.GMAIL_ERROR, "required": "ایمیل Gmail خود را وارد کنید."},
        widget=forms.EmailInput(
            attrs={
                "class": "field__input",
                "autocomplete": "email",
                "inputmode": "email",
                "dir": "ltr",
                "data-format": "email",
                # Read by input-format.js: no code is announced for an address that will be refused.
                "pattern": r".+@[gG][mM][aA][iI][lL]\.[cC][oO][mM]",
            }
        ),
    )

    def clean_email(self) -> str:
        return otp.normalize_gmail(self.cleaned_data["email"])
