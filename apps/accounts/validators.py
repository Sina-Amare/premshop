"""What a customer types, in one form: digits, the mobile number, and Django's
password validators in this shop's words.

Django ships Persian translations of its validator messages, but they say
«گذرواژه» where every screen here says «رمز عبور». The rules themselves are
Django's, untouched; only the sentence changes. Staff are the only accounts with
a password, and they meet these on the panel's password page.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from django.contrib.auth import password_validation
from django.core.exceptions import ValidationError
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.core.formatting import to_panel_digits

_MOBILE_FORMAT = _("شماره‌ی موبایل باید ۱۱ رقم باشد و با ۰۹ شروع شود.")
_MOBILE_PREFIX = _("پیش‌شماره‌ی موبایل درست نیست.")
# Allocated Iranian mobile prefixes (0900-0905, 091x, 0920-0923, 093x, 0941, 0990-0996, 0998-0999);
# keep in sync with static/js/input-format.js.
# shortcut: operator prefix list is hardcoded, update when CRA allocates a new 09xx block.
_MOBILE_CORE = re.compile(r"9(?:0[0-5]|[13][0-9]|2[0-3]|41|9[0-689])[0-9]{7}")

PERSIAN_TO_ASCII_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def normalize_digits(value: str) -> str:
    """Persian ۰-۹ (and Arabic-Indic ٠-٩) to ASCII, without the invisible direction marks
    that text copied on a right-to-left phone carries.

    A customer who copies a code or a number as they were shown it, in Persian
    digits, would otherwise be told, correctly and uselessly, that it is wrong.
    """
    seen = "".join(ch for ch in value or "" if unicodedata.category(ch) != "Cf")
    return seen.strip().translate(PERSIAN_TO_ASCII_DIGITS)


def normalize_mobile_phone(value: str) -> str:
    if not isinstance(value, str) or len(value) > 32:
        raise ValidationError(_MOBILE_FORMAT)
    number = normalize_digits(value)
    if not number:
        return ""
    mobile = re.fullmatch(r"(?:\+98|0098|98)?0?(9[0-9]{9})", re.sub(r"[\s()-]", "", number))
    if not mobile:
        raise ValidationError(_MOBILE_FORMAT)
    if not _MOBILE_CORE.fullmatch(mobile.group(1)):
        raise ValidationError(_MOBILE_PREFIX)
    return "0" + mobile.group(1)


def phone_search_term(term: str) -> str:
    """A panel search, with a number pasted in any spelling turned into the stored one;
    any other text unchanged."""
    try:
        return normalize_mobile_phone(term) or term
    except ValidationError:
        return term


class MinimumLengthValidator(password_validation.MinimumLengthValidator):
    def validate(self, password: str, user: Any = None) -> None:
        if len(password) < self.min_length:
            raise ValidationError(self.get_help_text(), code="password_too_short")

    def get_help_text(self) -> str:
        return gettext("رمز عبور باید حداقل %(count)s کاراکتر باشد.") % {
            "count": to_panel_digits(self.min_length)
        }


class NumericPasswordValidator(password_validation.NumericPasswordValidator):
    def validate(self, password: str, user: Any = None) -> None:
        if password.isdigit():
            raise ValidationError(self.get_help_text(), code="password_entirely_numeric")

    def get_help_text(self) -> str:
        return gettext("رمز عبور نباید فقط عدد باشد.")


class CommonPasswordValidator(password_validation.CommonPasswordValidator):
    def validate(self, password: str, user: Any = None) -> None:
        try:
            super().validate(password, user)
        except ValidationError as exc:
            raise ValidationError(
                gettext("این رمز عبور رایج است. رمز دیگری انتخاب کنید."), code=exc.code
            ) from None

    def get_help_text(self) -> str:
        return gettext("رمز عبور نباید رایج باشد.")


class UserAttributeSimilarityValidator(password_validation.UserAttributeSimilarityValidator):
    def validate(self, password: str, user: Any = None) -> None:
        try:
            super().validate(password, user)
        except ValidationError as exc:
            raise ValidationError(
                gettext("رمزی انتخاب کنید که شبیه شماره‌ی موبایل یا ایمیلتان نباشد."), code=exc.code
            ) from None

    def get_help_text(self) -> str:
        return gettext("رمز عبور نباید شبیه شماره‌ی موبایل یا ایمیل شما باشد.")
