"""Non-secret activation input, validated before encryption."""

import re
import unicodedata

from django.core.exceptions import ValidationError
from django.core.validators import validate_email


def normalize_customer_input(kind: str, value: str | None) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str) or len(value) > 2000 or "\x00" in value:
        raise ValidationError("اطلاعات فعال‌سازی درست نیست.")
    # Marks a right-to-left chat leaves on a copied name; the half-space a name may hold stays.
    value = "".join(ch for ch in value if ch == "\u200c" or unicodedata.category(ch) != "Cf")
    value = unicodedata.normalize("NFC", value.strip())
    if kind == "none":
        if value:
            raise ValidationError("این محصول به اطلاعات فعال‌سازی نیاز ندارد.")
        return ""
    if kind == "email":
        if not value:
            raise ValidationError("ایمیل اکانت را وارد کنید.")
        try:
            validate_email(value)
        except ValidationError:
            raise ValidationError(
                "ایمیل اکانت را کامل و به شکل name@example.com وارد کنید."
            ) from None
        if len(value) > 254:
            raise ValidationError("ایمیل اکانت را کامل و به شکل name@example.com وارد کنید.")
        local, domain = value.rsplit("@", 1)
        return f"{local}@{domain.lower()}"
    if kind == "username":
        value = value.removeprefix("@")
        if not value:
            raise ValidationError("نام کاربری را وارد کنید.")
        if len(value) > 150 or not re.fullmatch(r"[\w.\-#\u200c]+", value):
            raise ValidationError("نام کاربری را بدون فاصله، لینک یا ایمیل وارد کنید.")
        return value
    raise ValidationError("نوع اطلاعات فعال‌سازی معتبر نیست.")
