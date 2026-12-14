"""Persian display helpers.

Convention: Persian digits in prices and dates,
Latin digits in inputs and technical identifiers. Money is stored in toman
as an integer-valued Decimal (ADR-0005) and rendered with thousands
separators. Datetimes are stored in UTC and displayed in Tehran time as a
Jalali date — Jalali never enters the database.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import jdatetime
from django.utils import timezone, translation
from django.utils.translation import gettext

PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
_LATIN_TO_PERSIAN = str.maketrans("0123456789", PERSIAN_DIGITS)
_PERSIAN_TO_LATIN = str.maketrans(PERSIAN_DIGITS, "0123456789")

JALALI_MONTHS = (
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)
# The English panel's names for the same months, as Iranians write them in Latin letters.
JALALI_MONTHS_EN = (
    "Farvardin",
    "Ordibehesht",
    "Khordad",
    "Tir",
    "Mordad",
    "Shahrivar",
    "Mehr",
    "Aban",
    "Azar",
    "Dey",
    "Bahman",
    "Esfand",
)


def to_persian_digits(value: object) -> str:
    """Render any value with Persian digits — display only, never for storage."""
    return str(value).translate(_LATIN_TO_PERSIAN)


def panel_is_english() -> bool:
    """Whether the panel is being read in English. The shop pages always run in Persian,
    so this is false for every customer-facing rendering."""
    return not (translation.get_language() or "fa").startswith("fa")


def to_panel_digits(value: object) -> str:
    """Persian digits while the panel speaks Persian, the plain ones on its English side,
    where Django's own counts and page numbers are already Latin."""
    return str(value) if panel_is_english() else to_persian_digits(value)


def to_latin_digits(value: str) -> str:
    """Normalise user input: Persian digits typed into a form become Latin."""
    return value.translate(_PERSIAN_TO_LATIN)


def mask_phone(phone: str) -> str:
    """A mobile number half hidden, «۰۹۱۲•••۶۷۸۹»: enough for its owner to know it,
    too little for anyone reading over a shoulder. Callers isolate it left to right,
    or the bullets flip its two halves in right-to-left text."""
    return to_persian_digits(f"{phone[:4]}•••{phone[-4:]}") if phone else ""


def format_toman(amount: Decimal | int, *, with_unit: bool = True) -> str:
    """Format a toman amount: Persian digits, thousands separators, «تومان».

    The separator is an ASCII comma, not U+066C. Iranian shops use the comma,
    it is what readers expect, and it is bidi class CS so it is absorbed safely
    in mixed text — whereas U+066C renders as a faint high comma in both of our
    faces and reads as a rendering fault (ADR-0016).
    """
    if with_unit and int(amount) == 0:
        return "رایگان"
    rendered = to_persian_digits(f"{int(amount):,}")
    return f"{rendered} تومان" if with_unit else rendered


def panel_toman(amount: Decimal | int, *, with_unit: bool = True) -> str:
    """format_toman for the operator panel: its English side writes «200,000 toman»."""
    if not panel_is_english():
        return format_toman(amount, with_unit=with_unit)
    if with_unit and int(amount) == 0:
        return gettext("رایگان")
    rendered = f"{int(amount):,}"
    return f"{rendered} {gettext('تومان')}" if with_unit else rendered


def _clock(seconds: int) -> str:
    hours, rest = divmod(max(0, int(seconds)), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_clock(seconds: int) -> str:
    """Hours, minutes and seconds left, the hours uncapped: «۱۴۸:۴۴:۰۶».

    A discount's clock shows it after its whole days (format_offer_clock). The hour field is padded even
    at zero. «۰۸:۴۰» alone could be read as eight hours and forty minutes,
    and «۰:۰۸:۴۰» reads as a stray digit; «۰۰:۰۸:۴۰» is unambiguous and is
    the shape Iranian shops use.
    """
    return to_persian_digits(_clock(seconds))


def format_offer_clock(seconds: int) -> str:
    """A discount's time left: whole days, then the ticking clock, «۶ روز و ۰۵:۰۸:۴۴»;
    under a day, the clock alone. static/js/deadlines.js draws the same shape."""
    days, rest = divmod(max(0, int(seconds)), 86400)
    clock = format_clock(rest)
    return f"{to_persian_digits(days)} روز و {clock}" if days else clock


def format_countdown(seconds: int) -> str:
    """How much time is left, at the granularity the reader can act on.

    Under a day: a clock, down to the second. Above it: days and hours — in
    the operator panel a clock reading ۴۱۲:۰۶:۵۵ is a number, not a deadline.
    The hour is dropped from «۳ روز» when it is zero, because «۳ روز و ۰ ساعت»
    reads as a bug. Only the panel shows it, so its English side gets «3 d 2 h».
    """
    seconds = max(0, int(seconds))
    if seconds < 86400:
        return to_panel_digits(_clock(seconds))
    days, hours = divmod(seconds // 3600, 24)
    figures = {"days": to_panel_digits(days), "hours": to_panel_digits(hours)}
    if not hours:
        return gettext("%(days)s روز") % figures
    return gettext("%(days)s روز و %(hours)s ساعت") % figures


def to_jalali(value: datetime | date) -> jdatetime.date:
    """Convert a stored datetime/date to its Jalali calendar date in Tehran time."""
    if isinstance(value, datetime):
        local = timezone.localtime(value) if timezone.is_aware(value) else value
        return jdatetime.date.fromgregorian(date=local.date())
    return jdatetime.date.fromgregorian(date=value)


def format_jalali(value: datetime | date | None, *, with_month_name: bool = True) -> str:
    """Render a Jalali date for display, e.g. «۱۰ شهریور ۱۴۰۵» or «۱۴۰۵/۰۶/۱۰»."""
    if value is None:
        return ""
    jalali = to_jalali(value)
    if with_month_name:
        return to_persian_digits(f"{jalali.day} {JALALI_MONTHS[jalali.month - 1]} {jalali.year}")
    return to_persian_digits(f"{jalali.year}/{jalali.month:02d}/{jalali.day:02d}")


def panel_jalali(value: datetime | date | None, *, with_month_name: bool = True) -> str:
    """format_jalali for the operator panel: its English side writes «15 Azar 1405»."""
    if value is None or not panel_is_english():
        return format_jalali(value, with_month_name=with_month_name)
    jalali = to_jalali(value)
    if with_month_name:
        return f"{jalali.day} {JALALI_MONTHS_EN[jalali.month - 1]} {jalali.year}"
    return f"{jalali.year}/{jalali.month:02d}/{jalali.day:02d}"


def panel_moment(value: datetime, *, seconds: bool = False) -> str:
    """A date and its Tehran time, «۱۵ آذر ۱۴۰۵، ۱۲:۱۱» or «15 Azar 1405, 12:11»."""
    local = timezone.localtime(value) if timezone.is_aware(value) else value
    clock = to_panel_digits(local.strftime("%H:%M:%S" if seconds else "%H:%M"))
    return f"{panel_jalali(local)}{', ' if panel_is_english() else '، '}{clock}"


def panel_decimal(value: Decimal | int | float | None) -> str:
    """Format a credit or count with thousands separators and no trailing zero decimals."""
    if value is None:
        return "—"
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    sign = "-" if dec < 0 else ""
    whole, _, frac = f"{abs(dec):.2f}".partition(".")
    frac = frac.rstrip("0")
    formatted = f"{sign}{int(whole):,}"
    if frac:
        sep = "." if panel_is_english() else "٫"
        formatted = f"{formatted}{sep}{frac}"
    return to_panel_digits(formatted)
