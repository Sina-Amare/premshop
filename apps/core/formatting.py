"""Persian display helpers.

Convention: Persian digits in prices and dates,
Latin digits in inputs and technical identifiers. Money is stored in toman
as an integer-valued Decimal (ADR-0005) and rendered with thousands
separators. Datetimes are stored in UTC and displayed in Tehran time as a
Jalali date — Jalali never enters the database.
"""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from datetime import date, datetime
from decimal import Decimal

import jdatetime
from django.utils import timezone, translation
from django.utils.translation import gettext

PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
_LATIN_TO_PERSIAN = str.maketrans("0123456789", PERSIAN_DIGITS)
# An Arabic keyboard types its own ten digits, which look almost the same.
_PERSIAN_TO_LATIN = str.maketrans(PERSIAN_DIGITS + "٠١٢٣٤٥٦٧٨٩", "0123456789" * 2)

# From Monday, as date.weekday() counts.
WEEKDAYS = ("دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه")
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


def panel_join(parts: Iterable[object]) -> str:
    """Words in a row, with the comma of the panel's language between them."""
    return (", " if panel_is_english() else "، ").join(str(part) for part in parts)


def panel_noun(name: object) -> str:
    """A model's name inside a sentence. An English label starts with a capital; the same name
    in the middle of a line does not («Delete this product»)."""
    text = str(name)
    return text[0].lower() + text[1:] if panel_is_english() and text[1:2].islower() else text


def panel_percent(value: object) -> str:
    """A share with the percent sign of the panel's language: «۳۰٪» or «30%»."""
    return f"{to_panel_digits(value)}{'%' if panel_is_english() else '٪'}"


def to_latin_digits(value: str) -> str:
    """Normalise user input: Persian or Arabic digits typed into a form become Latin."""
    return value.translate(_PERSIAN_TO_LATIN)


def mask_phone(phone: str) -> str:
    """A mobile number half hidden, «۰۹۱۲•••۶۷۸۹»: enough for its owner to know it,
    too little for anyone reading over a shoulder. Callers isolate it left to right,
    or the bullets flip its two halves in right-to-left text."""
    return to_panel_digits(f"{phone[:4]}•••{phone[-4:]}") if phone else ""


# Whether whoever reads this page of the panel may know people's mobile numbers. The panel's
# requests answer it (NumbersPerReader); anywhere else, a worker or a log, the answer is no.
numbers_shown: ContextVar[Callable[[], bool]] = ContextVar("numbers_shown", default=lambda: False)


def shown_phone(phone: str) -> str:
    """An account's number for whoever is reading: whole for those who may open accounts,
    half hidden and isolated left to right for everybody else."""
    return phone if numbers_shown.get()() else f"\u2066{mask_phone(phone)}\u2069"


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
    """A toman amount in the operator panel: «۲۰۰,۰۰۰ تومان», on its English side «200,000 toman».

    Zero stays a figure: a profit or a cost of nothing is not «رایگان», the shop's word for
    a price.
    """
    rendered = to_panel_digits(f"{int(amount):,}")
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


_TYPED_DATE = re.compile(r"(\d{4})([/.-])(\d{1,2})\2(\d{1,2})")
# What a paste from a chat or a sheet brings along: spaces, half-spaces and direction marks.
_UNSEEN = re.compile(r"[\s\u200c-\u200f\u202a-\u202e\u2066-\u2069]+")


def is_jalali_year(year: int) -> bool:
    return 1300 <= year < 1500


class NoSuchDay(ValueError):
    """A date written the right way, of a day its month does not have. `last` is the one it has."""

    def __init__(self, last: str) -> None:
        super().__init__("no such day")
        self.last = last


def _last_day(year: int, month: int) -> int:
    if not is_jalali_year(year):
        return monthrange(year, month)[1]
    if month < 7:
        return 31
    return 30 if month < 12 or jdatetime.date(year, 1, 1).isleap() else 29


def parse_panel_date(text: str) -> date:
    """The day a date box of the panel holds, typed as 1405/10/30, 1405-10-30 or 2027-01-20.

    The year says which calendar was meant: the two never overlap. A year in neither range is a
    typing mistake and raises ValueError, as an impossible day does (NoSuchDay). Read as
    Gregorian, «1405» was stored as a day of the year 784 of the Jalali calendar, and a
    discount that was meant to end in winter had already ended.
    """
    found = _TYPED_DATE.fullmatch(_UNSEEN.sub("", to_latin_digits(text)))
    if found is None:
        raise ValueError("not a date")
    year, month, day = int(found[1]), int(found[3]), int(found[4])
    if not is_jalali_year(year) and not 1900 <= year < 2200:
        raise ValueError("a year of neither calendar")
    if 1 <= month <= 12 and day > (last := _last_day(year, month)):
        raise NoSuchDay(f"{year}/{month:02d}/{last:02d}")
    if is_jalali_year(year):
        return jdatetime.date(year, month, day).togregorian()
    return date(year, month, day)


def input_jalali(value: datetime | date) -> str:
    """A day as a box holds it, «1405/10/30»: Jalali, with the Latin digits of every input."""
    jalali = to_jalali(value)
    return f"{jalali.year}/{jalali.month:02d}/{jalali.day:02d}"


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


def panel_weekday(value: date) -> str:
    """The day's name, «سه‌شنبه» or «Tuesday». Django's own Persian names break in two words."""
    return value.strftime("%A") if panel_is_english() else WEEKDAYS[value.weekday()]


def format_moment(value: datetime) -> str:
    """A date and its Tehran time for a customer: «۱۲ دی ۱۴۰۵، ساعت ۱۸:۰۵»."""
    local = timezone.localtime(value) if timezone.is_aware(value) else value
    return f"{format_jalali(local)}، ساعت {to_persian_digits(local.strftime('%H:%M'))}"


def panel_moment(value: datetime, *, seconds: bool = False) -> str:
    """A date and its Tehran time, «۱۵ آذر ۱۴۰۵، ۱۲:۱۱» or «15 Azar 1405, 12:11»."""
    local = timezone.localtime(value) if timezone.is_aware(value) else value
    clock = to_panel_digits(local.strftime("%H:%M:%S" if seconds else "%H:%M"))
    return panel_join((panel_jalali(local), clock))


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
